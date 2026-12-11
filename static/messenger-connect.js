const connectBody = document.body;
const connectBridge = connectBody.dataset.connectChannel === "max" ? window.WebApp : window.Telegram?.WebApp;
const emailForm = document.getElementById("connect-email-form");
const codeForm = document.getElementById("connect-code-form");
const emailInput = document.getElementById("connect-email");
const codeInput = document.getElementById("connect-code");
const status = document.getElementById("connect-status");
const done = document.getElementById("connect-done");
const buttons = [...emailForm.querySelectorAll("button"), ...codeForm.querySelectorAll("button")];
let requestedEmail = "";
let pending = false;

connectBridge?.ready?.();

async function submitConnection(action, email, code) {
  if (pending) return;
  pending = true;
  buttons.forEach((button) => { button.disabled = true; });
  status.textContent = action === "send" ? "Отправляем код…" : "Проверяем код…";
  try {
    const response = await fetch(connectBody.dataset.connectUrl, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action, email, code, init_data: connectBridge.initData}),
    });
    const data = await response.json();
    if (!response.ok || !data.ok) throw new Error(data.error || "Не удалось подключить аккаунт.");
    if (action === "send") {
      requestedEmail = email;
      emailForm.hidden = true;
      codeForm.hidden = false;
      status.textContent = `Код отправлен на ${email}. Если письма нет, проверьте папку «Спам».`;
      codeInput.value = "";
      codeInput.focus();
    } else {
      codeForm.hidden = true;
      done.hidden = false;
      status.textContent = data.notified ? "Аккаунт подключён." : "Аккаунт подключён. Подтверждение в чат доставить не удалось.";
      if (data.notified) connectBridge.close?.();
    }
  } catch (error) {
    status.textContent = error.message || "Не удалось подключить аккаунт. Попробуйте ещё раз.";
  } finally {
    pending = false;
    buttons.forEach((button) => { button.disabled = false; });
  }
}

if (!connectBridge?.initData) {
  emailForm.hidden = true;
  status.textContent = "Откройте подключение из чата с ботом.";
} else {
  emailForm.addEventListener("submit", (event) => {
    event.preventDefault();
    void submitConnection("send", emailInput.value.trim());
  });
  codeForm.addEventListener("submit", (event) => {
    event.preventDefault();
    void submitConnection("verify", requestedEmail, codeInput.value);
  });
  document.getElementById("connect-resend").addEventListener("click", () => {
    void submitConnection("send", requestedEmail);
  });
  document.getElementById("connect-change-email").addEventListener("click", () => {
    codeForm.hidden = true;
    emailForm.hidden = false;
    status.textContent = "";
    emailInput.focus();
  });
  document.getElementById("connect-close").addEventListener("click", () => connectBridge.close?.());
}
