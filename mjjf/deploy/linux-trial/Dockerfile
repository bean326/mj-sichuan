FROM python:3.11-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MJJF_DB=/scores/scores.sqlite3
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py scanner.py gpt_scan.py digit_scan.py scores.py ./
COPY models/score_digits.onnx ./models/
COPY static/ ./static/
COPY third_party/ ./third_party/
RUN python -c "from digit_scan import session; session()" \
    && groupadd --gid 19011 mjjf && useradd --uid 19011 --gid mjjf --no-create-home mjjf \
    && install -d -m 700 -o mjjf -g mjjf /scores
USER mjjf
CMD ["python", "app.py"]
