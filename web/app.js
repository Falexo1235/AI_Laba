"use strict";

const get = (id) => document.getElementById(id);
const state = { chat: null, config: null, marks: {}, drafts: new Map(), openActivity: new Map(), activeRun: null };

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Session-Token": state.config.token },
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Ошибка запроса.");
  return result;
}

function error(message) {
  const feedback = get("feedback");
  feedback.textContent = message;
  feedback.hidden = !message;
}

function changed(key, data) {
  const mark = JSON.stringify(data);
  if (state.marks[key] === mark) return false;
  state.marks[key] = mark;
  return true;
}

function itemUrl(id, suffix = "") {
  return "/api/chats/" + encodeURIComponent(id) + suffix;
}

function folderButton(chatId, kind, label, run) {
  const button = element("button", label, "ghost");
  button.type = "button";
  button.addEventListener("click", async () => {
    try {
      await api(itemUrl(chatId, "/open-folder"), { kind, run: run ?? null });
      error("");
    } catch (failure) { error(failure.message); }
  });
  return button;
}

async function selectChat(id) {
  if (state.chat) state.drafts.set(state.chat, get("task").value);
  state.chat = id;
  state.activeRun = null;
  get("stop").hidden = true;
  localStorage.setItem("modding-chat", id);
  state.marks = {};
  get("task").value = state.drafts.get(id) || "";
  get("messages").replaceChildren();
  get("request").replaceChildren();
  error("");
  await refresh();
}

async function createChat() {
  try {
    const item = await api("/api/chats", {});
    await selectChat(item.id);
    get("task").focus();
  } catch (failure) { error(failure.message); }
}

function renderChats(chats) {
  if (!changed("chats", [state.chat, chats])) return;
  const list = chats.map((chat) => {
    const button = element("button", chat.title, "chat-row");
    button.type = "button";
    button.title = chat.title;
    button.setAttribute("aria-current", String(chat.id === state.chat));
    button.addEventListener("click", () => selectChat(chat.id).catch((failure) => error(failure.message)));
    return button;
  });
  get("chats").replaceChildren(...list);
}

function renderActivity(key, events, active = false, heading = null) {
  const details = element("details", undefined, "message-activity");
  const title = heading ?? (active ? "Ход выполнения · сейчас" : "Ход выполнения");
  const entries = events.length ? events.map((text) => element("li", text))
    : [element("li", "Ожидаю первое действие.")];
  const list = element("ol", undefined, "events");
  list.append(...entries);
  details.append(element("summary", title), list);
  details.open = state.openActivity.get(key) ?? active;
  details.addEventListener("toggle", () => {
    if (details.isConnected) state.openActivity.set(key, details.open);
  });
  return details;
}

function renderMessages(chat, busy) {
  if (!changed("messages", [chat.messages, chat.events, chat.active_run_id, chat.folders.game, chat.work_plan, busy])) return;
  const space = get("conversation");
  const nearBottom = space.scrollHeight - space.clientHeight - space.scrollTop < 120;
  const list = get("messages");
  if (!chat.messages.length) {
    const empty = element("div", undefined, "empty");
    const text = chat.folders.game ? "Папка игры подключена. Опиши, что нужно изменить или создать."
      : "Опиши задачу или подключи существующий проект в доступах. Папку для нового проекта создам автоматически.";
    const sample = element("button", "Пример поручения", "sample");
    sample.type = "button";
    sample.addEventListener("click", () => {
      get("task").value = "Создай простой сайт-визитку с HTML и CSS. Проверь файлы.";
      get("task").focus();
    });
    empty.append(element("h2", "Над чем поработаем?"), element("p", text), sample);
    list.replaceChildren(empty);
  } else {
    const cards = chat.messages.map((message, index) => {
      const card = element("article", undefined, "message " + message.role);
      const label = { user: "Ты", assistant: "Ассистент", notice: "Система" }[message.role];
      card.append(element("small", label), message.role === "assistant" ? linkedMessage(message.text) : element("p", message.text));
      if (message.artifact) {
        const link = element("a", "Скачать ZIP");
        link.href = itemUrl(chat.id, "/artifact/" + encodeURIComponent(message.artifact));
        const actions = element("div", undefined, "result-actions");
        actions.append(link);
        if (message.result_id && message.artifact_path) {
          actions.append(folderButton(chat.id, "build", "Открыть папку сборки", message.result_id));
        }
        if (message.install_build && chat.folders.game) {
          const install = element("button", message.install_build.opened?.format === "zip" ? "Установить мод…" : "Установить DLL…", "secondary");
          install.disabled = busy;
          install.onclick = () => openInstallation(chat.id, {action: "preview", artifact: message.artifact});
          actions.append(install);
        }
        card.append(actions);
        if (message.artifact_path) card.append(element("small", message.artifact_path));
      }
      if (message.workspace_path) {
        const source = element("div", undefined, "result-actions");
        source.append(folderButton(chat.id, "source", "Открыть исходники", message.result_id));
        source.append(element("small", message.workspace_path));
        card.append(source);
      }
      if (message.install_result?.installed && (chat.folders.game || chat.folder_roles?.game)) {
        const play = element("button", "Запустить игру…", "primary");
        play.disabled = busy;
        play.onclick = () => openGameLaunch(chat.id);
        card.append(play);
      }
      const recent = !busy && index === chat.messages.length - 1 ? chat.events : [];
      const events = message.activity ?? recent;
      if (message.role !== "user" && events.length) {
        card.append(renderActivity(chat.id + ":" + (message.result_id ?? index), events));
      }
      if (typeof message.usage?.prompt_tokens === "number") {
        const { prompt_tokens, generated_tokens, model_seconds } = message.usage;
        const usage = prompt_tokens + " входных · " + generated_tokens + " выходных токенов · " +
          Math.round(model_seconds) + " с модели";
        card.append(element("small", usage));
      }
      return card;
    });
    if (busy) cards.push(renderActivity(chat.id + ":" + chat.active_run_id, chat.events, true));
    if (chat.work_plan?.remaining?.length) {
      cards.push(renderActivity(chat.id + ":plan", [chat.work_plan.goal, ...chat.work_plan.remaining],
        false, "Оставшийся план"));
    }
    list.replaceChildren(...cards);
  }
  if (nearBottom) space.scrollTop = space.scrollHeight;
}

function linkedMessage(text) {
  const paragraph = element("p");
  const links = /\[([^\]\n]+)\]\((https?:\/\/[^\s<>]+?)\)|https?:\/\/[^\s<>]+/g;
  let position = 0;
  for (const match of text.matchAll(links)) {
    paragraph.append(document.createTextNode(text.slice(position, match.index)));
    const raw = match[2] || match[0];
    const address = match[2] ? raw : raw.replace(/[.,!):;]+$/, "");
    try {
      const url = new URL(address);
      if (url.username || url.password) throw new Error("Invalid link");
      const link = element("a", match[1] || address);
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      paragraph.append(link, document.createTextNode(raw.slice(address.length)));
    } catch { paragraph.append(document.createTextNode(match[0])); }
    position = match.index + match[0].length;
  }
  paragraph.append(document.createTextNode(text.slice(position)));
  return paragraph;
}

async function modify(chatId, fields) {
  try {
    await api(itemUrl(chatId, "/permissions"), fields);
    error("");
    await refresh();
    return true;
  } catch (failure) { error(failure.message); return false; }
}

function renderPermissions(chat, busy) {
  if (!changed("permissions", [chat.folders, chat.commands, chat.folder_scopes, chat.command_scopes,
    chat.external_access, chat.folder_grants, chat.folder_roles, busy, chat.working_path])) return;
  const scopeLabel = (scope) => scope === "session" ? "До перезапуска" : "Постоянно";
  const rows = (chat.folder_grants || []).map(({path, mode, scope}) => {
    const row = element("div", undefined, "folder-row");
    const heading = element("div", undefined, "folder-heading");
    const revoke = element("button", "Убрать", "quiet");
    revoke.type = "button";
    revoke.disabled = busy;
    revoke.addEventListener("click", () => modify(chat.id, { kind: "grant", path, mode: null }));
    heading.append(element("span", mode === "write" ? "Чтение и запись" : "Чтение"), revoke);
    row.append(heading, element("code", path), element("small", scopeLabel(scope) + " · с подпапками", "grant-scope"));
    return row;
  });
  get("folders").replaceChildren(...(rows.length ? rows : [element("p", "Папки пока не подключены.", "muted")]));
  const known = {...chat.folders, ...chat.folder_roles};
  get("known-folders").replaceChildren(...(Object.keys(known).length ? [element("p", "Пути в этом чате", "muted"),
    ...Object.entries(known).map(([role, path]) => {
      const row = element("div", undefined, "folder-row");
      const heading = element("div", undefined, "folder-heading");
      const discard = element("button", "Забыть путь", "quiet");
      discard.disabled = busy;
      discard.onclick = () => modify(chat.id, {kind: "forget_role", item: role});
      heading.append(element("small", (state.config.roles[role] || role) + (chat.folders[role] ? "" : " · ждёт разрешения")), discard);
      row.append(heading, element("code", path));
      return row;
    })] : []));
  const working = get("working-folder");
  working.replaceChildren();
  if (chat.working_path) {
    const row = element("div", undefined, "folder-row");
    row.append(element("strong", "Рабочая папка"), element("code", chat.working_path),
      folderButton(chat.id, "source", "Открыть в Проводнике"));
    working.append(row);
  }
  for (const control of get("grant-folder").elements) control.disabled = busy;
  const checks = Object.entries(state.config.commands).map(([name, description]) => {
    const label = element("label", description, "command");
    const toggle = element("input");
    toggle.type = "checkbox";
    toggle.checked = chat.commands.includes(name);
    toggle.disabled = busy;
    toggle.addEventListener("change", async () => {
      const allowed = toggle.checked;
      toggle.disabled = true;
      if (!await modify(chat.id, { kind: "command", item: name, allowed, scope: get("grant-scope").value })) toggle.checked = !allowed;
      toggle.disabled = false;
    });
    if (toggle.checked) label.title = scopeLabel(chat.command_scopes[name]);
    label.append(toggle);
    return label;
  });
  get("commands").replaceChildren(...checks);
  get("external-section").hidden = !chat.external_access.length;
  get("external-access").replaceChildren(...chat.external_access.map(({ path, scope }) => {
    const row = element("div", undefined, "folder-row");
    const revoke = element("button", "Отозвать", "quiet");
    revoke.type = "button";
    revoke.disabled = busy;
    revoke.addEventListener("click", () => modify(chat.id, { kind: "file", item: path, allowed: false }));
    row.append(element("code", path), element("small", scopeLabel(scope), "grant-scope"), revoke);
    return row;
  }));
}

function renderRequest(chat) {
  if (!changed("request", chat.pending)) return;
  const request = chat.pending;
  get("request").replaceChildren();
  if (!request) return;
  const folder = request.kind === "folder";
  const labels = { ...state.config.roles, ...state.config.commands, ...state.config.outputNames,
    external_file: "Чтение внешнего файла", git_init: "Создать репозиторий Git",
    git_commit: "Создать локальный коммит", restore_version: "Откат версии файла",
    shell: "Выполнить команду", apply_shell_changes: "Перенести изменения команды", mcp_connect: "Подключить MCP-сервер",
    install_bepinex: "Установить мод", github_search_repos: "Поиск репозиториев GitHub", github_releases: "Посмотреть релизы GitHub",
    folder_read: "Чтение папки и подпапок", folder_write: "Чтение и запись в папке и подпапках",
    search_web: "Поиск в интернете", read_documentation: "Чтение документации", analyze_files: "Проверить файлы скриптом" };
  const card = element("section", undefined, "request-card");
  card.append(element("strong", "Запрос доступа · " + (labels[request.item] || request.item)));
  if (request.reason) card.append(element("p", request.reason));
  if (request.path) card.append(element("code", request.path, "output-path"));
  if (request.kind === "shell") {
    card.append(element("p", request.details.shell + " · " + request.details.cwd + " · " + request.details.timeout + " с"));
    if (request.details.files) card.append(element("pre", request.details.files.join("\n"), "diff"));
  }
  if (request.kind === "install") {
    card.append(element("p", "Файлов к установке · " + (request.details.changes || 1)),
      element("code", "SHA-256 новой DLL · " + request.details.proposed, "hash"));
    showPackageFiles(card, request.details, false);
  }
  if (request.item === "git_commit") {
    const info = request.details;
    card.append(element("p", info.branch + " · " + info.author),
      element("p", info.files.join(", ")), element("pre", info.diff, "diff"));
  }
  let path = null;
  let picker;
  if (folder) {
    picker = element("button", "Выбрать папку…", "secondary");
    const selected = element("code", "Папка не выбрана", "output-path");
    picker.type = "button";
    picker.addEventListener("click", async () => {
      picker.disabled = true;
      try {
        const result = await api("/api/pick-folder", { kind: "input", item: request.item, chat: chat.id });
        if (result.path) {
          path = result.path;
          selected.textContent = path;
          for (const control of actions.children) control.disabled = false;
        }
        error("");
      } catch (failure) { error(failure.message); }
      finally { picker.disabled = false; }
    });
    card.append(selected, picker);
  }
  const choices = { once: folder || ["location", "folder_path"].includes(request.kind) ? "На это поручение" : "Один раз",
    session: "До перезапуска", permanent: "Постоянно для чата", deny: "Отклонить" };
  const actions = element("div", undefined, "request-actions");
  if (request.kind === "restore") {
    const open = element("button", "Просмотреть откат", "secondary");
    open.onclick = () => openRestore(chat.id, request.details.version, request.id).catch(e => error(e.message));
    actions.append(open);
  }
  for (const choice of request.choices) {
    const caption = ["git", "install"].includes(request.kind) && choice === "once" ? labels[request.item] : choices[choice];
    const button = element("button", caption, choice === "deny" ? "ghost" : "secondary");
    button.type = "button";
    if (folder && choice !== "deny") button.disabled = true;
    button.addEventListener("click", async () => {
      if (folder && choice !== "deny" && !path) return;
      for (const control of actions.children) control.disabled = true;
      try {
        await api(itemUrl(chat.id, "/decision"), {
          request: request.id, choice, path: folder && choice !== "deny" ? path : undefined,
        });
        error("");
        await refresh();
      } catch (failure) {
        error(failure.message);
        for (const [index, control] of [...actions.children].entries()) {
          control.disabled = folder && !path && request.choices[index] !== "deny";
        }
      }
    });
    actions.append(button);
  }
  card.append(actions);
  get("request").append(card);
}

function renderVersions(chat, list, busy) {
  if (!changed("versions", [chat.id, list, busy])) return;
  const rows = list.map(v => {
    const row = element("div", undefined, "folder-row");
    row.append(element("strong", v.path), element("small",
      new Date(v.created * 1000).toLocaleString("ru") + " · " + v.action, "grant-scope"));
    if (v.external && v.root) row.append(element("code", v.root, "hash"));
    if (v.skipped) row.append(element("small", "Файл свыше 1 МиБ · сохранён хеш", "grant-scope"));
    if (v.available) {
      const open = element("button", "Просмотреть откат", "quiet");
      open.disabled = busy;
      open.onclick = () => openRestore(chat.id, v.id).catch(e => error(e.message));
      row.append(open);
    }
    return row;
  });
  get("versions").replaceChildren(...(rows.length ? rows : [element("p", "Сохранённых версий в этой папке пока нет.")]));
}

async function openInstallation(chat, request) {
  const dialog = get("install-dialog");
  const preview = get("install-preview");
  const feedback = get("install-feedback");
  const rollback = request.action === "rollback-preview";
  get("install-title").textContent = rollback ? "Откат установки" : "Установка мода";
  feedback.textContent = "";
  preview.replaceChildren(element("p", "Проверяю файл…"));
  if (!dialog.open) dialog.showModal();
  try {
    const plan = await api(itemUrl(chat, "/installations"), request);
    const target = element("code", plan.path, "hash");
    const multiple = (plan.files?.length || 0) > 1;
    const description = multiple
      ? (rollback ? (plan.already ? "Файлы уже в предыдущем состоянии." : plan.changed ? "Часть файлов изменилась после установки. Сверь изменения перед откатом." : "Будут восстановлены прежние файлы пакета.")
        : plan.same ? "Этот пакет уже установлен." : !plan.backup ? "Резервная копия превышает лимит истории." : "Файлы к установке · " + plan.changes)
      : rollback
      ? (plan.already ? "DLL уже в предыдущем состоянии." : (plan.changed ? "DLL изменилась после установки. Сверь хеши перед откатом. " : "") +
         (plan.remove ? "Откат удалит установленную DLL." : "Откат восстановит прежнюю DLL."))
      : (plan.same ? "Эта версия уже установлена." : !plan.backup ? "Прежняя DLL превышает лимит резервной копии." :
         (plan.replace ? "DLL будет заменена. Предыдущая версия сохранится в истории." : "Будет добавлена новая DLL."));
    const intended = rollback ? plan.previous : plan.proposed;
    preview.replaceChildren(target, element("p", description),
      element("code", "Сейчас · " + (plan.current === "missing" ? "файл отсутствует" : plan.current), "hash"),
      element("code", (rollback ? "После отката · " : "После установки · ") + (intended === "missing" ? "файл отсутствует" : intended), "hash"));
    showPackageFiles(preview, plan, rollback);
    if (rollback ? plan.already : plan.same || !plan.backup) return;
    const confirm = element("button", rollback ? (plan.changed ? "Всё равно откатить" : "Откатить установку") : (multiple ? "Установить мод" : "Установить DLL"), "primary");
    confirm.onclick = async () => {
      confirm.disabled = true;
      try {
        await api(itemUrl(chat, "/installations"), rollback
          ? {action: "rollback", version: request.version, current: plan.current,
             currents: plan.files ? Object.fromEntries(plan.files.map(file => [file.version, file.current])) : undefined,
             mode: plan.changed ? "force" : "restore"}
          : {action: "install", artifact: request.artifact, token: plan.token});
        preview.replaceChildren(target, element("p", rollback ? "Установка отменена." : multiple ? "Мод установлен." : "DLL установлена."));
        await refresh();
      } catch (failure) { feedback.textContent = failure.message; }
    };
    preview.append(confirm);
  } catch (failure) { preview.replaceChildren(); feedback.textContent = failure.message; }
}

function showPackageFiles(container, plan, rollback) {
  if ((plan.files?.length || 0) > 1) {
    const details = element("details");
    details.append(element("summary", "Файлы пакета · " + plan.files.length));
    for (const file of plan.files) {
      const state = rollback ? file.already ? "уже восстановлен" : file.changed ? "файл изменён" : "можно откатить" :
        file.same ? "совпадает" : file.replace ? "будет заменён" : "будет добавлен";
      details.append(element("p", (file.relative || file.path) + " · " + state));
      if (rollback && file.changed && !file.already) details.append(element("code", "Сейчас · " + file.current + " · После отката · " + file.previous, "hash"));
    }
    container.append(details);
  }
  if (plan.preserved?.length) container.append(element("p", "Сохранены настройки: " + plan.preserved.join(", ")));
  if (plan.skipped?.length) container.append(element("p", "В ZIP остались файлы вне папки плагина: " + plan.skipped.join(", ")));
}

function renderInstallations(chat, entries, busy) {
  if (!changed("installations", [chat.id, entries, busy])) return;
  const rows = entries.map((entry) => {
    const row = element("div", undefined, "folder-row");
    row.append(element("code", entry.path, "hash"), element("small", new Date(entry.created * 1000).toLocaleString("ru")));
    if (entry.count > 1) row.append(element("small", "Файлов в установке · " + entry.count));
    if (entry.available) {
      const rollback = element("button", "Просмотреть откат", "quiet");
      rollback.disabled = busy;
      rollback.onclick = () => openInstallation(chat.id, {action: "rollback-preview", version: entry.id});
      row.append(rollback);
    }
    return row;
  });
  get("installations").replaceChildren(...(rows.length ? rows : [element("p", "Установок в этой папке пока нет.")]));
}

get("bepinex-setup").onclick = async () => {
  const chat = state.chat;
  const dialog = get("install-dialog");
  const preview = get("install-preview");
  const feedback = get("install-feedback");
  get("install-title").textContent = "Установка BepInEx";
  feedback.textContent = "";
  preview.replaceChildren(element("p", "Проверяю папку игры…"));
  if (!dialog.open) dialog.showModal();
  try {
    const plan = await api(itemUrl(chat, "/bepinex-setup"), {action: "preview"});
    const source = element("a", "Официальный архив на GitHub");
    source.href = plan.url;
    source.target = "_blank";
    source.rel = "noopener";
    const details = element("details");
    details.append(element("summary", "Файлы установки · " + plan.files.length),
      element("pre", plan.files.join("\n"), "diff"));
    const confirm = element("button", "Скачать и установить", "primary");
    preview.replaceChildren(element("code", plan.directory, "hash"),
      element("p", "BepInEx " + plan.version + " · " + plan.executable + " · " + plan.architecture),
      source, element("code", "SHA-256 архива · " + plan.sha256, "hash"), details, confirm);
    confirm.onclick = async () => {
      confirm.disabled = true;
      feedback.textContent = "Скачиваю и проверяю официальный архив…";
      try {
        const result = await api(itemUrl(chat, "/bepinex-setup"), {action: "install", token: plan.token});
        preview.replaceChildren(element("p", "BepInEx " + result.version + " установлен."),
          element("p", "Запусти игру один раз, чтобы BepInEx создал папки и настройки."));
        feedback.textContent = "";
        await refresh();
      } catch (failure) { feedback.textContent = failure.message; }
    };
  } catch (failure) { preview.replaceChildren(); feedback.textContent = failure.message; }
};

get("game-launch").onclick = () => openGameLaunch(state.chat);
async function openGameLaunch(chat) {
  const dialog = get("install-dialog");
  const preview = get("install-preview");
  const feedback = get("install-feedback");
  get("install-title").textContent = "Запуск игры";
  feedback.textContent = "";
  preview.replaceChildren(element("p", "Ищу игровой EXE…"));
  if (!dialog.open) dialog.showModal();
  try {
    const plan = await api(itemUrl(chat, "/game-launch"), {action: "preview"});
    const executable = element("code", plan.executable, "hash");
    const confirm = element("button", "Запустить игру", "primary");
    preview.replaceChildren(executable, confirm);
    confirm.onclick = async () => {
      confirm.disabled = true;
      try {
        await api(itemUrl(chat, "/game-launch"), {action: "launch", token: plan.token});
        preview.replaceChildren(executable, element("p", "Команда запуска передана Windows."));
        await refresh();
      } catch (failure) { feedback.textContent = failure.message; }
    };
  } catch (failure) { preview.replaceChildren(); feedback.textContent = failure.message; }
}

let restoreContext = null;
async function cancelRestore() {
  const ctx = restoreContext;
  restoreContext = null;
  get("restore-dialog").close();
  if (ctx?.request) await api(itemUrl(ctx.chat, "/decision"), { request: ctx.request, choice: "deny" });
  await refresh();
}

async function openRestore(chat, version, request = null, compare = false) {
  const payload = { version, request };
  const view = await api(itemUrl(chat, "/version-preview"), { ...payload, compare });
  if (chat !== state.chat) return;
  restoreContext = { chat, version, request };
  const dialog = get("restore-dialog");
  if (!dialog.open) dialog.showModal();
  get("restore-path").textContent = view.absolute_path || view.path;
  get("restore-state").textContent = view.already ? "Файл уже в предыдущем состоянии." :
    (view.changed ? "Текущий SHA-256 отличается от версии агента. " : "Файл совпадает с версией агента. ") +
    (view.remove ? "До правки этого файла не было. Полный откат удалит файл." : "Полный откат восстановит предыдущую версию.") +
    (view.current_size > 1048576 ? " Текущий файл превышает 1 МиБ, его копия при откате будет пропущена." : "");
  const comparison = get("restore-comparison");
  comparison.replaceChildren();
  get("restore-error").textContent = "";
  const actions = get("restore-actions");
  actions.replaceChildren();
  function button(label, fn, cls = "secondary") {
    const b = element("button", label, cls);
    b.onclick = async () => {
      for (const control of actions.children) control.disabled = true;
      try { await fn(); }
      catch (failure) { get("restore-error").textContent = failure.message; }
      finally { for (const control of actions.children) control.disabled = false; }
    };
    actions.append(b);
  }
  async function apply(mode, content) {
    await api(itemUrl(chat, "/restore"), { ...payload, current: view.current, mode, content });
    restoreContext = null;
    dialog.close();
    await refresh();
  }
  if (compare) {
    const format = h => h === "missing" ? "отсутствует" : h;
    for (const [label, hash] of [["Сейчас", view.current], ["После правки агента", view.agent],
                                 ["До правки агента", view.previous]]) {
      comparison.append(element("small", label + " · " + format(hash), "hash"));
    }
    if (view.merge_note) comparison.append(element("p", view.merge_note));
    if (typeof view.merged === "string") {
      for (const [label, value] of [["Изменения после правки агента", view.user_diff],
                                    ["Изменения агента", view.agent_diff],
                                    ["Сейчас", view.current_text], ["После правки агента", view.agent_text],
                                    ["До правки агента", view.previous_text]]) {
        const section = element("details");
        section.open = label === "Изменения после правки агента";
        section.append(element("summary", label), element("pre", value, "diff"));
        comparison.append(section);
      }
      const label = element("label", view.conflict ? "Разрешите пересечения в итоговом тексте" : "Итог после переноса правок");
      const editor = element("textarea");
      editor.spellcheck = false;
      editor.value = view.merged;
      const initial = editor.value;
      label.append(editor);
      comparison.append(label);
      button("Сохранить итоговый текст", () => {
        let result = editor.value === initial ? view.merged : editor.value;
        if (editor.value !== initial && view.merged.includes("\r\n")) result = result.replace(/\n/g, "\r\n");
        return apply("merge", result);
      }, "primary");
    }
  }
  if (!view.already) {
    if (!compare && view.changed) button("Сравнить и перенести изменения", () => openRestore(chat, version, request, true));
    button(view.changed ? "Всё равно откатить" : "Откатить", () => apply(view.changed ? "force" : "restore"));
  }
  button("Обновить сравнение", () => openRestore(chat, version, request, compare), "ghost");
  button("Отменить откат", cancelRestore, "ghost");
}

get("restore-dialog").addEventListener("cancel", event => {
  event.preventDefault();
  cancelRestore().catch(e => { get("restore-error").textContent = e.message; });
});
get("history-panel").addEventListener("toggle", () => refresh().catch(e => error(e.message)));

function renderAccess(policy, busy) {
  if (!changed("access", [policy, busy])) return;
  const scope = get("grant-scope");
  scope.querySelector('[value="permanent"]').disabled = !policy.allow_permanent;
  if (!policy.allow_permanent && scope.value === "permanent") scope.value = "session";
  get("access-status").textContent = busy ? "Настройки можно изменить после завершения поручений." : "Общие для всех чатов";
  get("access-policy").replaceChildren(...Object.entries(state.config.accessNames).map(([key, title]) => {
    const label = element("label", title, "command");
    const control = element("input");
    control.type = "checkbox";
    control.checked = policy[key];
    control.disabled = busy;
    control.addEventListener("change", async () => {
      control.disabled = true;
      try {
        await api("/api/access-policy", { [key]: control.checked });
        error("");
        await refresh();
      } catch (failure) {
        control.checked = policy[key];
        error(failure.message);
      } finally { control.disabled = false; }
    });
    label.append(control);
    return label;
  }));
}

function renderOutputs(outputs) {
  if (!changed("outputs", outputs)) return;
  const rows = Object.entries(state.config.outputNames).map(([item, title]) => {
    const row = element("div", undefined, "output-row");
    const actions = element("div", undefined, "output-actions");
    const choose = element("button", "Выбрать…", "secondary");
    choose.type = "button";
    choose.addEventListener("click", async () => {
      choose.disabled = true;
      try {
        const selected = await api("/api/pick-folder", { kind: "output", item });
        if (selected.path) renderOutputs(await api("/api/outputs", { item, path: selected.path }));
        error("");
      } catch (failure) { error(failure.message); }
      finally { choose.disabled = false; }
    });
    actions.append(choose);
    if (outputs.custom.includes(item)) {
      const reset = element("button", "Сбросить", "quiet");
      reset.type = "button";
      reset.addEventListener("click", async () => {
        reset.disabled = true;
        try {
          renderOutputs(await api("/api/outputs", { item, path: null }));
          error("");
        } catch (failure) { error(failure.message); }
        finally { reset.disabled = false; }
      });
      actions.append(reset);
    }
    row.append(element("strong", title), element("code", outputs[item], "output-path"), actions);
    return row;
  });
  get("output-folders").replaceChildren(...rows);
}

let refreshing = false;
let refreshAgain = false;
async function refresh() {
  if (refreshing) { refreshAgain = true; return; }
  refreshing = true;
  try {
    const id = state.chat;
    const [chats, chat, outputs, policy, versions, installations] = await Promise.all([
      api("/api/chats"), id ? api(itemUrl(id)) : null, api("/api/outputs"), api("/api/access-policy"),
      id && get("history-panel").open ? api(itemUrl(id, "/versions")) : null,
      id && get("installations-panel").open ? api(itemUrl(id, "/installations")).catch(() => []) : null,
    ]);
    renderOutputs(outputs);
    renderAccess(policy, chats.some((item) => ["running", "waiting", "stopping"].includes(item.status)));
    if (id !== state.chat) return;
    renderChats(chats);
    if (!chat) return;
    const busy = ["running", "waiting", "stopping"].includes(chat.status);
    state.activeRun = chat.active_run_id;
    get("title").textContent = chat.title;
    get("send").disabled = busy;
    get("stop").hidden = !chat.active_run_id;
    get("stop").disabled = chat.status === "stopping";
    get("activity").textContent = chat.status === "stopping" ? "Останавливаю поручение…"
      : chat.status === "waiting" ? "Нужно решение владельца"
      : chat.status === "running" ? "Ассистент работает…" : "";
    renderMessages(chat, busy);
    renderPermissions(chat, busy);
    renderRequest(chat);
    if (versions) renderVersions(chat, versions, busy);
    get("installations-panel").hidden = !chat.folders.game;
    get("bepinex-setup").hidden = !chat.folders.game;
    get("bepinex-setup").disabled = busy;
    get("game-launch").hidden = !(chat.folders.game || chat.folder_roles?.game);
    get("game-launch").disabled = busy;
    if (installations) renderInstallations(chat, installations, busy);
    if (changed("events", chat.events)) {
      get("events").replaceChildren(...(chat.events.length ? chat.events.map((text) => element("li", text))
        : [element("li", "Действия появятся после запуска.")]));
    }
  } finally {
    refreshing = false;
    if (refreshAgain) {
      refreshAgain = false;
      queueMicrotask(() => refresh().catch((failure) => error(failure.message)));
    }
  }
}

get("new-chat").addEventListener("click", createChat);
get("scope-toggle").addEventListener("click", () => {
  const panel = get("permissions");
  panel.hidden = !panel.hidden;
  document.body.classList.toggle("panel-closed", panel.hidden);
  get("scope-toggle").setAttribute("aria-expanded", String(!panel.hidden));
  if (!panel.hidden && window.matchMedia("(max-width: 720px)").matches) panel.scrollIntoView();
});
get("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = get("task");
  if (!state.chat || !text.value.trim() || get("send").disabled) return;
  const id = state.chat;
  const task = text.value;
  get("send").disabled = true;
  try {
    await api(itemUrl(id, "/run"), { task });
    state.drafts.delete(id);
    if (id === state.chat && text.value === task) text.value = "";
    error("");
    await refresh();
  } catch (failure) {
    get("send").disabled = false;
    error(failure.message);
  }
});
get("task").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
  event.preventDefault();
  if (!get("send").disabled) get("composer").requestSubmit();
});
get("stop").addEventListener("click", async () => {
  const id = state.chat;
  const run = state.activeRun;
  if (!id || !run || get("stop").disabled) return;
  get("stop").disabled = true;
  try {
    await api(itemUrl(id, "/stop"), {run});
    if (id === state.chat) error("");
  } catch (failure) {
    if (id === state.chat) error(failure.message);
  }
  await refresh().catch((failure) => error(failure.message));
});
get("grant-folder").addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = state.chat;
  const mode = get("folder-mode").value;
  const scope = get("grant-scope").value;
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  try {
    const selected = await api("/api/pick-folder", { kind: "grant", item: mode, chat: id });
    if (selected.path) await modify(id, { kind: "grant", mode, path: selected.path, scope });
    else error("");
  } catch (failure) { error(failure.message); }
  finally { if (id === state.chat) button.disabled = false; }
});

async function boot() {
  state.config = await api("/api/session");
  get("model").textContent = state.config.model;
  const chats = await api("/api/chats");
  const stored = localStorage.getItem("modding-chat");
  if (!chats.length) await createChat();
  else await selectChat(chats.some((chat) => chat.id === stored) ? stored : chats[0].id);
  window.setInterval(() => refresh().catch((failure) => error(failure.message)), 1000);
}
boot().catch((failure) => error(failure.message));

let serviceSettings = null;
let proxySettings = null;
const numericGateway = new Set(["context", "daily_tokens", "daily_usd", "input_per_million", "output_per_million"]);
async function loadSettings() {
  serviceSettings = await api("/api/services");
  renderWorkSettings(await api("/api/outputs"));
  const gateway = get("gateway-settings");
  for (const [name, value] of Object.entries(serviceSettings.gateway)) {
    if (gateway.elements[name]) gateway.elements[name].value = value;
  }
  gateway.elements.key.value = "";
  const telegram = serviceSettings.telegram;
  get("telegram-status").textContent = telegram.token_set
    ? "@" + telegram.username + (telegram.owner ? " · аккаунт привязан" : " · ожидает привязки") +
      (telegram.enabled ? "" : " · приостановлен") + (telegram.error ? " · " + telegram.error : "")
    : "Создай бота через @BotFather и введи его токен здесь.";
  get("telegram-toggle").textContent = telegram.enabled ? "Приостановить" : "Включить";
  get("telegram-toggle").disabled = !telegram.token_set;
  get("telegram-pair").disabled = !telegram.token_set;
  get("mcp-settings").elements.servers.value = JSON.stringify(serviceSettings.mcp_servers, null, 2);
  const search = get("search-settings");
  search.elements.provider.value = serviceSettings.search_provider;
  search.elements.key.value = "";
  get("brave-key-label").hidden = search.elements.provider.value !== "brave";
  get("search-key-state").textContent = serviceSettings.search_key_set ? "Ключ Brave сохранён." : "DuckDuckGo работает без ключа.";
  get("tracing-settings").elements.endpoint.value = serviceSettings.otlp_endpoint;
  get("model").textContent = serviceSettings.gateway.model;
  await loadProxySettings();
  gatewayMode();
}

function renderWorkSettings(outputs) {
  get("work-settings-path").textContent = outputs.custom.includes("work") ? outputs.work : "Стандартная папка профиля Комодера";
  get("work-reset").disabled = !outputs.custom.includes("work");
}
get("work-choose").onclick = () => settingsAction(async () => {
  const selection = await api("/api/pick-folder", {kind: "output", item: "work"});
  if (!selection.path) return;
  await api("/api/outputs", {item: "work", path: selection.path});
  renderWorkSettings(await api("/api/outputs"));
  await refresh();
});
get("work-reset").onclick = () => settingsAction(async () => {
  await api("/api/outputs", {item: "work", path: null});
  renderWorkSettings(await api("/api/outputs"));
  await refresh();
});

function gatewayMode() {
  const provider = get("gateway-settings").elements.provider.value;
  const managed = provider === "managed_litellm";
  get("managed-proxy").hidden = !managed;
  get("managed-hint").hidden = !managed;
  for (const label of document.querySelectorAll("[data-gateway-manual]")) {
    label.hidden = managed;
    label.querySelector("input").disabled = managed;
  }
  get("external-key-label").hidden = provider !== "litellm";
}
get("gateway-settings").elements.provider.onchange = gatewayMode;

function proxyBackend(changed = false) {
  const form = get("proxy-settings");
  const backend = form.elements.backend.value;
  const address = backend === "ollama" || backend === "compatible";
  get("proxy-base-label").hidden = !address;
  form.elements.api_base.required = address;
  get("proxy-key-label").hidden = backend === "ollama";
  get("proxy-clear-label").hidden = backend === "ollama";
  form.elements.model.placeholder = backend === "ollama" ? "qwen3.5:4b" : "Имя модели у провайдера";
  if (changed) {
    form.elements.api_base.value = backend === "ollama" ? "http://127.0.0.1:11434" : "";
    form.elements.model.value = backend === "ollama" ? "qwen3.5:4b" : "";
    form.elements.key.value = "";
    form.elements.clear_key.checked = false;
    get("proxy-key-status").textContent = "При смене провайдера прежний ключ удаляется. Введи ключ нового провайдера.";
  }
}
get("proxy-settings").elements.backend.onchange = () => proxyBackend(true);

function renderProxy(data) {
  proxySettings = data;
  get("proxy-status").textContent = data.message + " · LiteLLM " + data.version;
  get("proxy-log").textContent = data.logs.join("\n") || "Запусков пока не было.";
  get("proxy-fields").disabled = data.active;
  get("proxy-save").disabled = data.active;
  get("proxy-start").disabled = data.active;
  get("proxy-stop").disabled = !data.active || data.state === "stopping";
}

async function loadProxySettings() {
  const data = await api("/api/proxy");
  const form = get("proxy-settings");
  for (const [name, value] of Object.entries(data.config)) {
    if (name === "autostart") form.elements[name].checked = value;
    else form.elements[name].value = value;
  }
  form.elements.key.value = "";
  form.elements.clear_key.checked = false;
  get("proxy-key-status").textContent = data.key_set ? "Ключ сохранён на этом компьютере." : "Ключ не задан. Для локальной Ollama он не нужен.";
  proxyBackend();
  renderProxy(data);
}

async function proxyAction(action) {
  const form = get("proxy-settings");
  if (action !== "stop" && !form.reportValidity()) return;
  get("proxy-feedback").textContent = "";
  try {
    const data = {action};
    if (action !== "stop") {
      data.config = {};
      for (const name of Object.keys(proxySettings.config)) {
        data.config[name] = name === "autostart" ? form.elements[name].checked :
          ["port", "context"].includes(name) ? Number(form.elements[name].value) : form.elements[name].value.trim();
      }
      if (!["ollama", "compatible"].includes(data.config.backend)) data.config.api_base = "";
      if (form.elements.clear_key.checked) data.key = "";
      else if (form.elements.key.value) data.key = form.elements.key.value;
    }
    renderProxy(await api("/api/proxy", data));
    form.elements.key.value = "";
    await loadSettings();
    get("proxy-feedback").textContent = action === "save" ? "Настройки сохранены. Выбрано подключение через встроенный LiteLLM." : "";
  } catch (failure) { get("proxy-feedback").textContent = failure.message; }
}
get("proxy-settings").onsubmit = event => { event.preventDefault(); proxyAction("save"); };
get("proxy-start").onclick = () => proxyAction("start");
get("proxy-stop").onclick = () => proxyAction("stop");
let proxyPolling = false;
setInterval(async () => {
  if (proxyPolling || !get("settings-dialog").open || get("managed-proxy").hidden) return;
  proxyPolling = true;
  try { renderProxy(await api("/api/proxy")); }
  catch (failure) { get("proxy-feedback").textContent = failure.message; }
  finally { proxyPolling = false; }
}, 1500);

async function settingsAction(action) {
  get("settings-feedback").textContent = "";
  try {
    await action();
    get("settings-feedback").textContent = "Сохранено";
  } catch (failure) { get("settings-feedback").textContent = failure.message; }
}

get("settings-open").onclick = async () => {
  get("settings-dialog").showModal();
  await settingsAction(loadSettings);
  get("settings-feedback").textContent = "";
};
for (const button of document.querySelectorAll("[data-close]")) {
  button.onclick = () => get(button.dataset.close).close();
}
get("gateway-settings").onsubmit = event => {
  event.preventDefault();
  settingsAction(async () => {
    const form = event.target;
    const gateway = {};
    for (const name of Object.keys(serviceSettings.gateway)) {
      if (form.elements[name]) gateway[name] = numericGateway.has(name) ? Number(form.elements[name].value) : form.elements[name].value.trim();
    }
    const updates = { gateway };
    if (form.elements.key.value) updates.llm_key = form.elements.key.value;
    await api("/api/services", updates);
    await loadSettings();
  });
};
get("telegram-settings").onsubmit = event => {
  event.preventDefault();
  settingsAction(async () => {
    await api("/api/services", { telegram: { token: event.target.elements.token.value } });
    event.target.elements.token.value = "";
    await loadSettings();
  });
};
get("telegram-toggle").onclick = () => settingsAction(async () => {
  await api("/api/services", { telegram: { enabled: !serviceSettings.telegram.enabled } });
  await loadSettings();
});
get("telegram-pair").onclick = () => settingsAction(async () => {
  const result = await api("/api/telegram-pair", {});
  const link = element("a", "Открыть бота и нажать Start");
  link.href = result.url;
  link.target = "_blank";
  link.rel = "noopener";
  get("telegram-pairing").replaceChildren(link, element("p", "Код действует 10 минут. Команда для бота /start " + result.code));
});
get("mcp-settings").onsubmit = event => {
  event.preventDefault();
  settingsAction(async () => {
    await api("/api/services", { mcp_servers: JSON.parse(event.target.elements.servers.value) });
    await loadSettings();
  });
};
get("search-settings").elements.provider.onchange = event => {
  get("brave-key-label").hidden = event.target.value !== "brave";
};
get("search-settings").onsubmit = event => {
  event.preventDefault();
  settingsAction(async () => {
    const {provider, key} = event.target.elements;
    const changes = {search_provider: provider.value};
    if (key.value) changes.search_key = key.value;
    await api("/api/services", changes);
    await loadSettings();
  });
};
get("tracing-settings").onsubmit = event => {
  event.preventDefault();
  settingsAction(async () => {
    await api("/api/services", { otlp_endpoint: event.target.elements.endpoint.value.trim() });
    await loadSettings();
  });
};
async function refreshDashboard() {
  if (!get("dashboard-dialog").open) return;
  const data = await api("/api/dashboard");
  const panel = get("dashboard");
  const today = data.today;
  panel.replaceChildren(element("p", "За сегодня · " + (today.input + today.output).toLocaleString("ru") +
    " токенов · " + Number(today.usd).toFixed(4) + " USD · " + today.calls + " вызовов"),
    element("p", "Зарезервировано " + today.reserved.toLocaleString("ru") +
    " токенов. Денежная оценка использует заданные тарифы."));
  if (data.otlp_error) panel.append(element("p", data.otlp_error, "feedback"));
  panel.append(element("h3", "Задачи"));
  for (const task of data.tasks) {
    const row = element("div", undefined, "folder-row");
    row.append(element("strong", task.text.slice(0, 130)), element("p", task.channel + " · " + task.state));
    if (task.state === "queued") {
      const cancel = element("button", "Убрать из очереди", "quiet");
      cancel.onclick = async () => {
        await api("/api/queue-cancel", { id: task.id });
        await refreshDashboard();
      };
      row.append(cancel);
    }
    panel.append(row);
  }
  panel.append(element("h3", "Вызовы модели"));
  for (const item of data.recent) panel.append(element("p", item.model + " · " + item.purpose +
    " · " + item.state + " · " + (item.input + item.output) + " токенов"));
  panel.append(element("h3", "Трассы"));
  for (const span of data.traces.slice(0, 12)) panel.append(element("p", span.name + " · " +
    Math.round((span.end - span.start) / 1000000) + " мс · " + (span.ok ? "готово" : "ошибка")));
}
get("dashboard-open").onclick = () => {
  get("dashboard-dialog").showModal();
  refreshDashboard().catch(e => error(e.message));
};
setInterval(() => refreshDashboard().catch(e => error(e.message)), 3000);
