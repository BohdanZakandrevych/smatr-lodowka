import argparse

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the read-only PostgreSQL offers API.")
    parser.add_argument("--host", default="127.0.0.1", help="Interface to bind.")
    parser.add_argument("--port", type=int, default=8000, help="API port.")
    args = parser.parse_args()
    uvicorn.run("api:app", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
