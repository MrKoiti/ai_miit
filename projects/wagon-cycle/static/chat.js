const conversation = document.querySelector("#conversation");
const welcome = document.querySelector("#welcome");
const message = document.querySelector("#message");
const composer = document.querySelector("#composer");
const status = document.querySelector("#status");
const controls = Array.from(document.querySelectorAll("button"));

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  if (response.status === 413) throw new Error("Сообщение слишком длинное.");
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Запрос не выполнен.");
  return result;
}

function append(turn) {
  for (const type of ["question", "answer"]) {
    const item = document.createElement("p");
    item.className = `message ${type}`;
    item.textContent = turn[type];
    conversation.append(item);
  }
}

async function run(action, pending) {
  controls.forEach((button) => { button.disabled = true; });
  status.textContent = pending;
  try {
    await action();
    status.textContent = "";
  } catch (error) {
    status.textContent = error.message || "Не удалось связаться с сервером.";
  } finally {
    controls.forEach((button) => { button.disabled = false; });
  }
}

async function send(path, body) {
  await run(async () => {
    append(await api(path, body));
    message.value = "";
    composer.scrollIntoView({block: "end"});
    message.focus({preventScroll: true});
  }, "Выполняется запрос…");
}

composer.addEventListener("submit", (event) => {
  event.preventDefault();
  if (message.value.trim()) send("/api/chat", {message: message.value});
});

document.querySelector("#reset").addEventListener("click", () => {
  run(async () => {
    await api("/api/reset", {});
    conversation.replaceChildren(welcome);
    message.value = "";
    message.focus();
  }, "Открывается новый диалог…");
});

document.querySelector("#sample").addEventListener("click", (event) => {
  const data = JSON.parse(event.currentTarget.dataset.example);
  message.value = `Какой оборот у вагона ${data.wagon_type} с грузом ${data.cargo} по маршруту ${data.origin} — ${data.destination} при погрузке ${data.load_date}?`;
  message.focus();
});

document.querySelector("#demo").addEventListener("click", () => send("/api/demo", {}));

run(async () => {
  const data = await api("/api/history");
  data.turns.forEach(append);
}, "Загружается диалог…");
