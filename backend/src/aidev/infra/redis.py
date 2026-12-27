from redis.asyncio import Redis

# Longer than the longest blocking read (api.chat.EVENTS_BLOCK_MS). redis-py's default of
# 5 s would cut an idle event stream off while it waits for the next event.
SOCKET_TIMEOUT_S = 30


def create_client(url: str) -> Redis:
    return Redis.from_url(url, socket_timeout=SOCKET_TIMEOUT_S)


async def ping(client: Redis) -> None:
    await client.ping()
