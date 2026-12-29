FROM node:24-bookworm-slim AS frontend
WORKDIR /build
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/index.html web/vite.config.ts web/tsconfig.json ./
COPY web/src ./src
RUN npm run build

FROM python:3.11-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt requirements-cloud.txt ./
RUN pip install --no-cache-dir -r requirements-cloud.txt
COPY admin_app.py competition.py competition_api.py competition_schema.sql mysql_schema.sql database.py ocr_client.py sichuan.py guobiao.py rulesets.py legacy_archive.py throttle.py ./
COPY --from=frontend /build/dist ./web/dist
RUN useradd --system --no-create-home --uid 19010 mjjf && install -d -o 19010 -g 19010 -m 0750 /app/data
USER 19010:19010
CMD ["python", "admin_app.py", "serve", "--host", "0.0.0.0", "--behind-proxy"]
