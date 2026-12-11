const maxAuthBody = document.body;
const maxAuthUrl = maxAuthBody.dataset.maxAuthUrl;
const maxAuthMode = maxAuthBody.dataset.maxAuthMode || "background";
const maxNextUrl = maxAuthBody.dataset.maxNextUrl || window.location.href;
const maxSessionUrl = maxAuthBody.dataset.maxSessionUrl;
const maxConnectAccountUrl = maxAuthBody.dataset.maxConnectAccountUrl;
const maxAuthStatus = document.getElementById("max-auth-status");
const maxKeepOpen = maxAuthBody.dataset.maxKeepOpen === "true";

async function bootstrapMaxAuth() {
  if (!maxAuthUrl || !window.WebApp?.initData) {
    if (maxAuthStatus && !maxKeepOpen) {
      maxAuthStatus.textContent = "Не удалось получить данные MAX mini app.";
    }
    return;
  }

  try {
    const response = await fetch(maxAuthUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      credentials: "same-origin",
      body: JSON.stringify({
        init_data: window.WebApp.initData,
        connect_in_app: Boolean(maxConnectAccountUrl),
      }),
    });
    const payload = await response.json();
    if (!response.ok || !payload.ok) {
      if (payload.connect_required && maxConnectAccountUrl) {
        window.location.replace(maxConnectAccountUrl);
        return;
      }
      if (payload.close_app && maxKeepOpen) {
        if (maxAuthStatus) maxAuthStatus.textContent = "Войдите в аккаунт Domovoice, чтобы звонить персонажам.";
        return;
      }
      if (payload.close_app && window.WebApp?.close) {
        window.WebApp.close();
        return;
      }
      throw new Error(payload.error || "Не удалось подключить аккаунт MAX.");
    }

    if (maxAuthMode === "redirect" && maxSessionUrl) {
      const sessionCheck = await fetch(maxSessionUrl, {credentials: "same-origin", cache: "no-store"});
      if (sessionCheck.status === 401) {
        if (maxAuthStatus) {
          maxAuthStatus.textContent = "MAX не сохранил вход. Откройте мини-приложение заново или войдите через браузер.";
        }
        const loginButton = document.getElementById("max-auth-login-button");
        if (loginButton) {
          loginButton.textContent = "Войти через браузер";
          loginButton.target = "_blank";
          loginButton.rel = "noopener noreferrer";
        }
        return;
      }
      if (!sessionCheck.ok) throw new Error("Не удалось проверить вход. Откройте мини-приложение заново.");
    }

    if (maxAuthStatus && payload.user?.name) {
      maxAuthStatus.textContent = `Привет, ${payload.user.name}! Открываем приложение…`;
    }

    if (maxAuthMode === "redirect") {
      window.location.replace(maxNextUrl);
    }
  } catch (error) {
    if (!maxKeepOpen && window.WebApp?.close && error?.message?.includes("не найдена привязанная учётная запись")) {
      window.WebApp.close();
      return;
    }
    if (maxAuthStatus) {
      maxAuthStatus.textContent = error.message || "Не удалось подключить аккаунт MAX.";
    }
  }
}

if (maxConnectAccountUrl && window.WebApp?.initDataUnsafe?.start_param === "connect_account") {
  window.location.replace(maxConnectAccountUrl);
} else {
  bootstrapMaxAuth();
}
