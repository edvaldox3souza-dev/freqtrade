import asyncio
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("ipv6_bridge")

async def forward(reader, writer):
    try:
        remote_reader, remote_writer = await asyncio.open_connection("127.0.0.1", 8000)
    except Exception as e:
        logger.error(f"Failed to connect to IPv4 backend: {e}")
        writer.close()
        await writer.wait_closed()
        return

    async def pipe(r, w):
        try:
            while not r.at_eof():
                data = await r.read(65536)
                if not data:
                    break
                w.write(data)
                await w.drain()
        except Exception:
            pass
        finally:
            try:
                w.close()
                await w.wait_closed()
            except Exception:
                pass

    await asyncio.gather(pipe(reader, remote_writer), pipe(remote_reader, writer))

async def main():
    server = await asyncio.start_server(forward, host="::1", port=8000)
    logger.info("IPv6 -> IPv4 Bridge listening on [::1]:8000 -> 127.0.0.1:8000")
    async with server:
        await server.serve_forever()

if __name__ == "__main__":
    asyncio.run(main())
