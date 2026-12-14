"""
Test-facing names for a UCaaS SIPREC source's wire format.

The builders live in tools/synthetic_siprec_source.py, which also plays the
source end to end; tests and the tool share one description of the offer
(two `sendonly` `RTP/SAVP` m-lines, `8 101` with `a=rtpmap:8 PCMU/8000`,
one `AES_CM_128_HMAC_SHA1_80` key per m-line), the rs-metadata with its
vendor block, and the session header.

The rs-metadata maps label 1 to the *second* participant on purpose, so a
test that passes cannot be relying on stream order.
"""

from tools.synthetic_siprec_source import (  # noqa: F401
    CALLEE,
    CALLER,
    PT_AUDIO,
    PT_DTMF,
    SESSION_HEADER,
    STREAM_1,
    STREAM_2,
    SUITE,
    TRANSFER_TARGET,
    VENDOR_NS,
    dtmf_event,
    multipart,
    mulaw_tone,
    new_inline_key,
    offer_sdp,
    parse_answer,
    request,
    rs_metadata,
    rtp_header,
    source_metadata,
    vendor_block,
)
