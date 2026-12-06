# Official Python image (from AWS's public mirror of Docker Hub) + Locust.
FROM public.ecr.aws/docker/library/python:3.12-slim
RUN pip install --no-cache-dir locust==2.32.4
WORKDIR /mnt/locust
ENTRYPOINT ["locust"]
