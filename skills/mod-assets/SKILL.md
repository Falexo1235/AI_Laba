---
name: mod-assets
description: Поиск и встраивание предоставленных текстур и Unity AssetBundle в мод.
---

# Подключение предоставленных ресурсов

Используй list_files с областью assets. attach_asset добавляет предоставленный PNG/JPEG или собранный Unity AssetBundle как встроенный ресурс DLL и возвращает его точное имя. Передавай его в Assembly.GetManifestResourceStream из кода плагина. Для текстур используй загрузку изображения Unity, для AssetBundle проверь целевую платформу и версию Unity. Для сырой FBX/OBJ потребуется предварительный импорт в редакторе Unity.
