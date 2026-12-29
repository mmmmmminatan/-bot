/* MBET site icon configuration.
 * Source image: /game-icon-originals/44BECEA8-76EF-416A-9F91-77E9B8B7E5A2.png
 * Keep the original artwork unchanged.
 */
(() => {
  const iconUrl = "/game-icon-originals/44BECEA8-76EF-416A-9F91-77E9B8B7E5A2.png?v=20261229-6";
  const addLink = (rel, sizes) => {
    const link = document.createElement("link");
    link.rel = rel;
    link.href = iconUrl;
    if (sizes) link.sizes = sizes;
    link.type = "image/png";
    document.head.appendChild(link);
  };

  addLink("icon", "any");
  addLink("shortcut icon");
  addLink("apple-touch-icon", "180x180");
})();
