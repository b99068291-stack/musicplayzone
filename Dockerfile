# استخدام بيئة بايثون رسمية وخفيفة
FROM python:3.13-slim

# منع بايثون من كتابة ملفات مؤقتة وتفعيل إخراج السجلات مباشرة
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# تحديث النظام وتثبيت FFmpeg و aria2 و Node.js (لمحرك yt-dlp EJS)
RUN apt-get update && \
    apt-get install -y ffmpeg aria2 nodejs && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# تحديد مسار العمل داخل السيرفر
WORKDIR /app

# نسخ ملفات البوت أولاً ثم تثبيت أحدث إصدار من المكتبات لمنع تجميد yt-dlp في الكاش
COPY . .
RUN pip install --no-cache-dir -U -r requirements.txt

# تشغيل السيرفر الموحد (الموقع + Webhook البوت) في عملية واحدة
CMD sh -c "exec uvicorn web_app:app --host 0.0.0.0 --port ${PORT:-8080}"