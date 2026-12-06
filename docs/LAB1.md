# Комодер на защите лабораторной № 1

Комодер — локальный персональный ассистент для обычных проектов и модов Unity Mono. Цикл выбора инструментов, правила доступа, очередь, память и интерфейсы написаны в этом репозитории. Модель подключается через единый шлюз расхода. LiteLLM, Ollama и контейнерный SDK работают как внешние компоненты.

## Где смотреть реализацию

| Что показать | Где находится |
| --- | --- |
| Цикл агента, native tool calling и сжатие внутри поручения | [`core/assistant.py`](../core/assistant.py) |
| Хранение сводки между поручениями | [`core/chat_context.py`](../core/chat_context.py) |
| Файлы, дерево, `AGENTS.md`, `SKILL.md` и разрешения | [`tools/project_tools.py`](../tools/project_tools.py), [`core/instructions.py`](../core/instructions.py), [`tools/folder_access.py`](../tools/folder_access.py) |
| Шлюз, бюджеты и управляемый LiteLLM | [`core/gateway.py`](../core/gateway.py), [`core/managed_proxy.py`](../core/managed_proxy.py) |
| MCP, песочница Bash и PowerShell | [`tools/mcp_client.py`](../tools/mcp_client.py), [`sandbox/shell_worker.py`](../sandbox/shell_worker.py), [`Dockerfile`](../Dockerfile) |
| Общая очередь, память и трассировка | [`core/state.py`](../core/state.py) |
| Веб, CLI, Telegram и напоминания | [`web/`](../web/), [`interfaces/webui.py`](../interfaces/webui.py), [`interfaces/komoder.py`](../interfaces/komoder.py), [`interfaces/telegram_channel.py`](../interfaces/telegram_channel.py) |
| Практический сценарий моддинга | [`skills/rework-bepinex/SKILL.md`](../skills/rework-bepinex/SKILL.md) |

## Сценарий демонстрации

1. Запустите сервис по [инструкции](../README.md#запуск-на-windows) и выберите установленную модель. Если демонстрируете LiteLLM, включите управляемый режим в настройках.
2. Откройте новый чат и попросите: «Создай `index.html` с заголовком „Привет, Комодер“ и прочитай файл после сохранения». Подтвердите запись и откройте ссылку на исходники. Для проверки границ доступа попробуйте чтение файла за пределами проекта и отклоните запрос.
3. Выполните `python .\komoder.py`, выберите тот же чат по номеру и продолжите работу обычным сообщением. Для третьего канала и напоминаний подключите собственного Telegram-бота в локальных настройках.
4. Откройте «Очередь и расход» и покажите вызовы модели, инструменты и токены. Для демонстрации сжатия продолжите длинный чат. Для MCP можно использовать тестовый stdio-сервер из [`tests/test_harness.py`](../tests/test_harness.py).
5. Если доступна тестовая игра Unity Mono, подключите её папку и предложите изменить тестовый BepInEx-мод. Покажите сводку сборки, путь ZIP и план установки с возможностью отката. Этот этап требует локальных файлов игры и подходит как демонстрация прикладной задачи.

## Воспроизводимая проверка

Сценарии ядра и харнесса работают с локальными тестовыми HTTP-серверами. Для них достаточно Python и Git в `PATH`, ключи и установленная модель не требуются.

```powershell
python -m unittest discover -s tests -v
```

После сборки образа дополнительные проверки запускаются из PowerShell:

```powershell
$env:KOMODER_TEST_CONTAINER = '1'
$env:MODASSISTANT_TEST_GIT = '1'
$env:KOMODER_TEST_PROXY = '1'
python -m unittest discover -s tests -v
```

PowerShell 7 работает внутри Linux-контейнера, поэтому Windows-специфичные команды ОС требуют отдельного окружения. Векторная память использует слова и символьные триграммы. Игровая сборка проверяется статически, а поведение мода — в самой игре. Доставка в Telegram требует собственного бота. Автономное развитие отдельного open-source-проекта относится к следующему этапу.
