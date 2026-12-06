---
name: inspect-dotnet
description: Найти игровые классы и методы Unity по словам из задачи, декомпилировать их и искать по сохранённому C# в этом чате.
---

# Анализ .NET DLL

Вызови `game_profile`, затем ищи по роли или действию. Для управляемого персонажа попробуй `player controller` и `player character`. Используй `search_symbols` без `assembly` для поиска по всем доступным DLL.

Из результата передай `assembly` и полный `type` в `decompile_type` как `type_name`. Для следующей части используй `next_offset`. Проверь объявление, тип результата и место использования, затем переходи к реализации.

В Комодере ищи сохранённый C# через `search_files` с `root="decompiled"`, `path="."`, `mode="text"`. В `read_decompiled` передай найденные `path` и `line` либо `saved_path` из декомпилятора. Плагин записывай отдельно в рабочий проект.

Для готового ZIP или DLL мода используй `builtin/rework-bepinex`.
