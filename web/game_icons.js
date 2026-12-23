(() => {
  "use strict";

  // Uploaded filenames identify the lobby game they replace.
  const aliases = {
    bj: "blackjack",
    bj2: "blackjack",
    bj2枚: "blackjack",
    blackjack2枚: "blackjack",
    crazytime: "crazytime",
    th: "treasurehunter",
    treasurehunt: "treasurehunter",
    coinflip: "coinflip",
    chickenclassicroad: "chickenclassicroad",
    chickenroad: "chickenroad",
    videoslot: "cheegyuslot"
  };

  function normalize(value) {
    return String(value || "")
      .toLocaleLowerCase()
      .normalize("NFKC")
      .replace(/\.(png|jpe?g|bmp|tiff?)$/i, "")
      .replace(/[\s_\-・.]/g, "");
  }

  function gameKey(icon) {
    const raw = normalize(icon && icon.name);
    return aliases[raw] || raw;
  }

  function cacheBustedUrl(icon) {
    const version = Number(icon.updated) || 0;
    return icon.url + (icon.url.includes("?") ? "&" : "?") + "v=" + version;
  }

  function appendUnmatchedIcon(target, icon, index) {
    const card = document.createElement("a");
    card.className = "game";
    card.dataset.category = "other";
    card.dataset.uploadedGameIcon = "true";
    card.href = icon.url;
    card.setAttribute("aria-label", icon.name || ("追加ゲームアイコン " + (index + 1)));

    const frame = document.createElement("div");
    frame.className = "game-icon";
    const image = document.createElement("img");
    image.src = cacheBustedUrl(icon);
    image.alt = icon.name || ("追加ゲームアイコン " + (index + 1));
    image.loading = "lazy";
    image.decoding = "async";
    frame.appendChild(image);
    card.appendChild(frame);

    const details = document.createElement("div");
    const title = document.createElement("div");
    title.className = "game-name";
    title.textContent = icon.name || ("追加ゲーム " + (index + 1));
    details.appendChild(title);
    card.appendChild(details);
    target.appendChild(card);
  }

  async function loadUploadedGameIcons() {
    const target = document.querySelector('.game-category[aria-labelledby="otherGamesTitle"] .games');

    try {
      const response = await fetch("/api/game-icons", { cache: "no-store" });
      if (!response.ok) throw new Error("Could not load uploaded game icons");
      const data = await response.json();
      const icons = Array.isArray(data.icons) ? data.icons : [];

      if (target) {
        target.querySelectorAll("[data-uploaded-game-icon]").forEach(card => card.remove());
      }

      const replaced = new Set();
      let unmatched = 0;

      icons.forEach((icon, index) => {
        if (!icon || typeof icon.url !== "string" ||
            !(icon.url.startsWith("/game-icon/uploaded/") || icon.url.startsWith("/api/game-icons/"))) return;

        const key = gameKey(icon);
        const matchingImages = [...document.querySelectorAll("img[data-game-icon]")]
          .filter(image => normalize(image.dataset.gameIcon) === key);

        if (matchingImages.length) {
          const url = cacheBustedUrl(icon);
          matchingImages.forEach(image => {
            image.src = url;
            image.removeAttribute("srcset");
            image.dataset.uploadedIcon = "true";
          });
          replaced.add(key);
          return;
        }

        if (target) {
          appendUnmatchedIcon(target, icon, unmatched++);
        }
      });

      document.dispatchEvent(new CustomEvent("mbet:game-icons-loaded", {
        detail: { count: icons.length, replaced: [...replaced] }
      }));
    } catch (error) {
      console.error("[GAME ICONS]", error);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", loadUploadedGameIcons, { once: true });
  } else {
    loadUploadedGameIcons();
  }
})();
