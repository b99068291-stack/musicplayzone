# استخدام بيئة بايثون رسمية وخفيفة
FROM python:3.13-slim

# منع بايثون من كتابة ملفات مؤقتة وتفعيل إخراج السجلات مباشرة
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# نسخ محرك Deno اللازم لفك تشفير روابط يوتيوب في yt-dlp الحديث
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# تحديث النظام وتثبيت FFmpeg والأدوات المساعدة بشكل إجباري
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg aria2 ca-certificates && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# تحديد مسار العمل داخل السيرفر
WORKDIR /app

# نسخ ملفات البوت أولاً ثم تثبيت أحدث إصدار من المكتبات لمنع تجميد yt-dlp في الكاش
COPY . .
RUN pip install --no-cache-dir -U -r requirements.txt

# أمر تشغيل البوت والموقع معاً مع إنهاء نظيف للعمليتين لمنع خطأ Conflict
CMD sh -c 'trap "kill 0" TERM INT; PORT=9999 python main.py & uvicorn web_app:app --host 0.0.0.0 --port ${PORT:-8080} & wait'