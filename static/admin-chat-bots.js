const modelSelect = document.querySelector("[data-bot-model]");
const modelStatus = document.getElementById("bot-model-status");

async function loadBotModels() {
  modelStatus.hidden = false;
  modelStatus.textContent = "Загружаем модели OpenAI…";
  try {
    const response = await fetch(modelSelect.dataset.modelsUrl, {cache: "no-store"});
    if (!response.ok) throw new Error();
    const {items} = await response.json();
    const currentOptions = new Set(Array.from(modelSelect.options, (option) => option.value));
    for (const model of items) {
      if (model.text_chat && !currentOptions.has(model.id)) {
        modelSelect.add(new Option(model.id, model.id));
      }
    }
    modelStatus.hidden = true;
  } catch {
    modelStatus.textContent = "Список моделей не загрузился. Обновите страницу, чтобы повторить.";
  }
}

void loadBotModels();
