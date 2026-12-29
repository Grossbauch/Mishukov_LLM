FROM python:3.14-slim
WORKDIR /app
COPY agent/requirements.txt agent/requirements.txt
RUN python -m pip install --no-cache-dir -r agent/requirements.txt
COPY agent/ agent/
ENV PYTHONUNBUFFERED=1
CMD ["python", "-X", "utf8", "agent/run_bot.py"]
