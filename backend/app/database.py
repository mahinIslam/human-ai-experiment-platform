from pymongo import AsyncMongoClient


def create_client(uri: str) -> AsyncMongoClient:
    return AsyncMongoClient(uri, timeoutMS=2_000, tz_aware=True)
