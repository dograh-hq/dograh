"""aiortc must complete a DTLS handshake with the installed cryptography.

Browser calls run over aiortc, whose DTLS comes from the OpenSSL bundled in the
cryptography wheel. A new cryptography release can break the handshake with no
change in this repo: cryptography 51 (OpenSSL 4.1) left every browser call stuck
at "connecting" (aiortc/aiortc#1525). Two peers in one process, over loopback
and without STUN, catch that without a browser.
"""

import asyncio

from aiortc import RTCConfiguration, RTCPeerConnection


async def _exchange_data_channel_message() -> None:
    config = RTCConfiguration(iceServers=[])
    offerer, answerer = RTCPeerConnection(config), RTCPeerConnection(config)
    try:
        received = asyncio.Event()

        @answerer.on("datachannel")
        def on_datachannel(channel):
            channel.on("message", lambda _message: received.set())

        channel = offerer.createDataChannel("probe")
        channel.on("open", lambda: channel.send("ping"))

        await offerer.setLocalDescription(await offerer.createOffer())
        await answerer.setRemoteDescription(offerer.localDescription)
        await answerer.setLocalDescription(await answerer.createAnswer())
        await offerer.setRemoteDescription(answerer.localDescription)
        await received.wait()
    finally:
        await offerer.close()
        await answerer.close()


async def test_aiortc_dtls_handshake_completes():
    await asyncio.wait_for(_exchange_data_channel_message(), timeout=10)
