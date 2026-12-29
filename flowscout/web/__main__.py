"""python -m flowscout.web -- starts the local operator UI on :8787."""
import argparse

import uvicorn

if __name__ == "__main__":
    # it takes nothing: --help says so and leaves, anything else is an error and starts no server
    argparse.ArgumentParser(prog="python -m flowscout.web", allow_abbrev=False, description=(
        "Start the local operator UI at http://127.0.0.1:8787. For another address or port: flowscout serve --help."
    )).parse_args()
    uvicorn.run("flowscout.web.app:app", host="127.0.0.1", port=8787, reload=False)
