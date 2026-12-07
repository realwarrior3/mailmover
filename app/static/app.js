(() => {
  "use strict";

  const onReady = (fn) => {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", fn, { once: true });
    } else {
      fn();
    }
  };

  onReady(() => {
    // Confirmation for destructive forms.
    document.querySelectorAll("form[data-confirm]").forEach((form) => {
      form.addEventListener("submit", (event) => {
        const message = form.getAttribute("data-confirm") || "Продовжити?";
        if (!window.confirm(message)) {
          event.preventDefault();
        }
      });
    });

    // Select-all checkboxes. Disabled checkboxes are ignored.
    document.querySelectorAll("input[data-check-all]").forEach((master) => {
      const scope = master.closest("form") || document;
      const items = () =>
        Array.from(scope.querySelectorAll("input[data-check-item]")).filter(
          (item) => !item.disabled
        );
      master.addEventListener("change", () => {
        items().forEach((item) => {
          item.checked = master.checked;
        });
      });
      const syncMaster = () => {
        const all = items();
        const selected = all.filter((item) => item.checked).length;
        master.checked = all.length > 0 && selected === all.length;
        master.indeterminate = selected > 0 && selected < all.length;
      };
      items().forEach((item) => item.addEventListener("change", syncMaster));
      syncMaster();
    });

    // Export page: automatically submit when account selection changes.
    document.querySelectorAll("select[data-auto-submit]").forEach((select) => {
      select.addEventListener("change", () => {
        const form = select.closest("form");
        if (!form) return;
        const selects = Array.from(form.querySelectorAll("select[data-auto-submit]"));
        const hasValue = selects.some((item) => item.value);
        if (hasValue) form.requestSubmit();
      });
    });

    // Sensible default port when IMAP security mode changes.
    const mode = document.querySelector("select[data-imap-mode]");
    const port = document.querySelector("#port");
    if (mode && port) {
      const defaults = { ssl: "993", starttls: "143", none: "143" };
      const previous = new Set(Object.values(defaults));
      mode.addEventListener("change", () => {
        const current = port.value.trim();
        if (!current || previous.has(current)) {
          port.value = defaults[mode.value] || "993";
        }
      });
    }
  });
})();
