FROM ros:humble-ros-base-jammy

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Keep the ROS Python packages from the base image visible to the application.
RUN python3 -m venv --system-site-packages /opt/picking-venv
COPY requirements.txt /tmp/picking-requirements.txt
RUN /opt/picking-venv/bin/python -m pip install --no-cache-dir -r /tmp/picking-requirements.txt

ENV PATH="/opt/picking-venv/bin:${PATH}"
WORKDIR /workspace

# Source is mounted read-only at runtime. Credentials and databases are never
# copied into image layers. The inherited ROS entrypoint sources Humble.
CMD ["python", "tools/run_server.py", "--port", "18000"]
