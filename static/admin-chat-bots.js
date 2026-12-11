const modelSelects = document.querySelectorAll("[data-bot-model]");
const modelStatus = document.getElementById("bot-model-status");

async function loadBotModels() {
  modelStatus.hidden = false;
  modelStatus.textContent = "Загружаем модели OpenAI…";
  try {
    const response = await fetch(modelSelects[0].dataset.modelsUrl, {cache: "no-store"});
    if (!response.ok) throw new Error();
    const {items} = await response.json();
    const chatModels = items.filter((model) => model.text_chat);
    for (const select of modelSelects) {
      const currentOptions = new Set(Array.from(select.options, (option) => option.value));
      for (const model of chatModels) {
        if (!currentOptions.has(model.id)) select.add(new Option(model.id, model.id));
      }
    }
    modelStatus.hidden = true;
  } catch {
    modelStatus.textContent = "Список моделей не загрузился. Обновите страницу, чтобы повторить.";
  }
}

if (modelSelects.length) void loadBotModels();
