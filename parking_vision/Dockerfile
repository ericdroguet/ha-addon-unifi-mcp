FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3-opencv python3-numpy ca-certificates curl && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN curl -fL --retry 3 https://github.com/PINTO0309/MobileNet-SSD-RealSense/raw/refs/heads/master/caffemodel/MobileNetSSD/MobileNetSSD_deploy.caffemodel -o model.caffemodel && echo '994d30a8afaa9e754d17d2373b2d62a7dfbaaf7a  model.caffemodel' | sha1sum -c - && curl -fL --retry 3 https://github.com/PINTO0309/MobileNet-SSD-RealSense/raw/refs/heads/master/caffemodel/MobileNetSSD/MobileNetSSD_deploy.prototxt -o model.prototxt && echo '25c8404cecdef638c2bd9ac7f3b46a8b96897deb  model.prototxt' | sha1sum -c -
COPY vision.py protect_registry.py .
CMD ["/usr/bin/python3","-u","/app/vision.py"]
