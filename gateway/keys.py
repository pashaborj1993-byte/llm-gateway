"""Small CLI for API keys.

python -m gateway.keys new          # print a new key and its hash
python -m gateway.keys hash gw-...  # print the hash of an existing key
"""

import secrets
import sys

from gateway.teams import KEY_PREFIX, hash_key


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def main(argv: list[str]) -> int:
    if argv[:1] == ["new"]:
        key = new_key()
        print(f"key:  {key}\nhash: {hash_key(key)}")
        print("Give the key to the team. Put only the hash in teams.yaml.", file=sys.stderr)
        return 0
    if len(argv) == 2 and argv[0] == "hash":
        print(hash_key(argv[1]))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
