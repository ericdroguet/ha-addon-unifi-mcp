FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl unzip ca-certificates && rm -rf /var/lib/apt/lists/*
RUN set -eux; case "$(dpkg --print-architecture)" in arm64) arch=arm64; hash=164b757ee0c0389508e6e17e129b0080f7733d8b3108e0bd1d7fe31e01016f97;; amd64) arch=amd64; hash=fa53182b766aeaceb652d86aee291c48daf7b90b5d73586dba370f4c1801325e;; *) exit 1;; esac; curl -fsSL "https://github.com/openai/tunnel-client/releases/download/v0.0.21/tunnel-client-runtime-v0.0.21-linux-${arch}.zip" -o /tmp/tunnel.zip; echo "$hash  /tmp/tunnel.zip" | sha256sum -c -; unzip -q /tmp/tunnel.zip -d /tmp/tunnel; binary="$(find /tmp/tunnel -type f -name tunnel-client-runtime | head -n 1)"; test -n "$binary"; install -m 755 "$binary" /usr/local/bin/tunnel-client-runtime; /usr/local/bin/tunnel-client-runtime --version; rm -rf /tmp/tunnel /tmp/tunnel.zip
RUN pip install --no-cache-dir 'mcp==1.26.0' 'httpx==0.28.1'
COPY main.py history.py admin.py legacy_radio.py client_history.py test_client_history.py /
RUN cd / && python -m unittest -v test_client_history && python -m py_compile main.py history.py client_history.py
CMD ["python","-u","/main.py"]
