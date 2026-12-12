FROM node:22-bookworm-slim AS frontend
WORKDIR /app/web/chicken-road
COPY web/chicken-road/package.json ./
RUN npm install
COPY web/chicken-road/ ./
RUN npm run build

FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
COPY --from=frontend /app/web/static/chicken-road/ ./web/static/chicken-road/
ENV PYTHONUNBUFFERED=1
CMD ["python", "web_only.py"]
