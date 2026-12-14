#!/usr/bin/env python3
"""
SIPREC SRS to vCon Server

Main entry point for the SIPREC Session Recording Server that converts
SIP conversations into vCon format.
"""

import asyncio
import logging
import os
import signal
import sys
import argparse
from pathlib import Path
from typing import Optional

from siprec_srs.config import ConfigManager, Config
from siprec_srs.sip_server import SIPRECServer
from siprec_srs.vcon_converter import VConConverter
from siprec_srs.storage_handler import StorageHandler
from siprec_srs.webhook_delivery import WebhookDelivery
from siprec_srs.health_server import HealthServer
from siprec_srs.signing import Signer, SigningError
from siprec_srs.pipeline import SegmentJoiner, SessionPipeline


class SIPRECSRSApp:
    """Main application class for SIPREC SRS server."""
    
    def __init__(self, config: Config):
        self.config = config
        self.sip_server: Optional[SIPRECServer] = None
        self.vcon_converter = VConConverter(
            lawful_basis_config=config.lawful_basis,
            media_config=config.media,
        )
        self.storage_handler = StorageHandler(config.storage)
        self.webhook_delivery = WebhookDelivery(config.webhooks)

        # Signing is loaded eagerly so missing/invalid keys fail at startup,
        # not on the first session.
        self.signer: Optional[Signer] = None
        if config.signing.enabled:
            if not config.signing.private_key_path:
                raise SigningError(
                    "signing.enabled is true but signing.private_key_path is unset"
                )
            password = (
                config.signing.private_key_password.encode('utf-8')
                if config.signing.private_key_password else None
            )
            self.signer = Signer.from_pem_file(
                config.signing.private_key_path, password=password
            )
            logging.info(f"Signing enabled (key: {config.signing.private_key_path})")

        self.health_server: Optional[HealthServer] = (
            HealthServer(
                host=config.health.host,
                port=config.health.port,
                webhook_stats_provider=self.webhook_delivery.get_stats,
                vcon_dir=self.storage_handler.storage_path,
                auth_token=os.getenv("SIPREC_VCON_API_TOKEN"),
            )
            if config.health.enabled
            else None
        )
        self.pipeline = SessionPipeline(
            config, self.vcon_converter, self.storage_handler,
            self.webhook_delivery, signer=self.signer)
        self.joiner: Optional[SegmentJoiner] = None
        self.running = False
        
        # Set up logging
        self._setup_logging()
        
        # Set up signal handlers
        self._setup_signal_handlers()
    
    def _setup_logging(self):
        """Set up logging configuration."""
        log_level = getattr(logging, self.config.logging.level.upper(), logging.INFO)
        
        # Configure root logger
        logging.basicConfig(
            level=log_level,
            format=self.config.logging.format,
            handlers=[]
        )
        
        # Add console handler
        console_handler = logging.StreamHandler()
        console_handler.setLevel(log_level)
        console_handler.setFormatter(logging.Formatter(self.config.logging.format))
        logging.getLogger().addHandler(console_handler)
        
        # Add file handler if configured
        if self.config.logging.file:
            try:
                log_file = Path(self.config.logging.file)
                log_file.parent.mkdir(parents=True, exist_ok=True)
                
                file_handler = logging.FileHandler(log_file)
                file_handler.setLevel(log_level)
                file_handler.setFormatter(logging.Formatter(self.config.logging.format))
                logging.getLogger().addHandler(file_handler)
                
                logging.info(f"Logging to file: {log_file}")
            except Exception as e:
                logging.warning(f"Could not set up file logging: {e}")
        
        logging.info(f"Logging level: {self.config.logging.level}")
    
    def _setup_signal_handlers(self):
        """Set up signal handlers for graceful shutdown."""
        def signal_handler(signum, frame):
            logging.info(f"Received signal {signum}, shutting down...")
            asyncio.create_task(self.stop())
        
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
    
    async def start(self):
        """Start the SIPREC SRS server."""
        try:
            logging.info("Starting SIPREC SRS server...")
            
            # Start webhook delivery
            await self.webhook_delivery.start()

            # Start health/metrics server
            if self.health_server is not None:
                await self.health_server.start()
            
            # Start SIP server
            self.sip_server = SIPRECServer(self.config)
            if self.config.segments.enabled:
                self.joiner = SegmentJoiner(
                    self.config.segments.window, self.sip_server.segment_key,
                    self.pipeline.handle_segments, self.sip_server.live_segment_keys)
            self.sip_server.set_session_complete_callback(self._on_session_complete)
            await self.sip_server.start()
            
            self.running = True
            logging.info("SIPREC SRS server started successfully")
            
            # Keep running until stopped
            while self.running:
                await asyncio.sleep(1)
            
        except Exception as e:
            logging.error(f"Error starting server: {e}")
            raise
    
    async def stop(self):
        """Stop the SIPREC SRS server."""
        try:
            logging.info("Stopping SIPREC SRS server...")
            
            self.running = False
            
            # Stop SIP server
            if self.sip_server:
                await self.sip_server.stop()

            # Emit any transfer segments still waiting out their window.
            if self.joiner is not None:
                await self.joiner.flush()
            
            # Stop health server
            if self.health_server is not None:
                await self.health_server.stop()

            # Stop webhook delivery
            await self.webhook_delivery.stop()
            
            logging.info("SIPREC SRS server stopped")
            
        except Exception as e:
            logging.error(f"Error stopping server: {e}")
    
    async def _on_session_complete(self, session):
        """Hand a finished SIPREC session (post-BYE) to the pipeline.

        The pipeline resolves the tenant and lawful basis, builds the vCon,
        and either signs, stores and delivers it or, when no basis applies,
        quarantines it. See siprec_srs/pipeline.py.
        """
        try:
            if self.joiner is not None:
                await self.joiner.add(session)
            else:
                await self.pipeline.handle(session)
        except Exception as e:
            logging.error(f"Error processing session {session.session_id}: {e}",
                          exc_info=True)


async def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(description="SIPREC SRS to vCon Server")
    parser.add_argument("--config", "-c", help="Path to configuration file")
    parser.add_argument("--env-file", "-e", help="Path to environment file")
    parser.add_argument("--log-level", "-l",
                       choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                       help="Logging level")

    args = parser.parse_args()
    
    try:
        # Load configuration
        config_manager = ConfigManager()
        
        if args.config:
            config = config_manager.load_from_file(args.config)
        elif args.env_file:
            # Load environment variables from file
            from dotenv import load_dotenv
            load_dotenv(args.env_file)
            config = config_manager.load_from_env()
        else:
            # Try to load from default config file
            config_file = Path("config.yaml")
            if config_file.exists():
                config = config_manager.load_from_file(str(config_file))
            else:
                # Load from environment variables
                config = config_manager.load_from_env()
        
        # Override log level if specified
        if args.log_level:
            config.logging.level = args.log_level
        
        # Validate configuration
        if not config_manager.validate_config(config):
            logging.error("Invalid configuration")
            sys.exit(1)
        
        # Create and start application
        app = SIPRECSRSApp(config)
        await app.start()
        
    except KeyboardInterrupt:
        logging.info("Received keyboard interrupt")
    except Exception as e:
        logging.error(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
