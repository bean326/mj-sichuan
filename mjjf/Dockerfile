FROM python:3.11-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY ocr_service.py digit_scan.py scanner.py scores.py ./
COPY models/score_digits.onnx ./models/
RUN echo '6d00c0f6cb49192ab1461778e27772496b408b3502aaac71d1e79be394c5599e  models/score_digits.onnx' | sha256sum -c - \
    && python -c 'from digit_scan import session; session()' \
    && useradd --system --no-create-home --uid 19011 mjjf
USER 19011:19011
CMD ["python", "ocr_service.py", "--warmup"]
