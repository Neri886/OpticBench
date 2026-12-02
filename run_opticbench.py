"""One-command launcher for OpticBench local Web application."""

import uvicorn

if __name__ == "__main__":
    print("Starting OpticBench at http://127.0.0.1:8765 ...")
    uvicorn.run("opticbench.server:app", host="127.0.0.1", port=8765, reload=False)
