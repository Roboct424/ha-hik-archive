# Hik Archive для Home Assistant

Просмотр архива записей Hikvision/HiWatch DVR/NVR через Home Assistant — локально, без Hik-Connect и без нативных плагинов браузера.

- Интеграция `hik_archive` (config flow): адрес регистратора, логин, пароль (ISAPI Digest).
- Панель «Архив камер» в сайдбаре: выбор канала и даты → список записей → воспроизведение фрагмента (1–30 мин, со смещением от начала записи) и скачивание MP4.
- Запись забирается через `ISAPI/ContentMgmt/download` (Hikvision `IMKH` + MPEG-PS) и на лету ремуксится `ffmpeg` в fragmented MP4 (`-c:v copy`, без перекодирования).
- Доступ к API/потоку только по подписанным HA-путям (`auth/sign_path`), как в Web Panels.

Требует `ffmpeg` в контейнере Home Assistant (проверяется в панели: если не найден — будет предупреждение).
