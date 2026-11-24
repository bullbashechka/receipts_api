// Периодический опрос, который не работает на скрытой вкладке и не накладывается сам на себя.

/**
 * startPolling(task, 3000): task вызывается каждые 3 секунды, пока вкладка видна, и сразу при
 * возвращении на неё. Возвращает { stop, refresh }.
 */
export function startPolling(task, intervalMs) {
  let running = false;
  let stopped = false;

  async function tick() {
    if (stopped || running || document.visibilityState !== "visible") return;
    running = true;
    try {
      await task();
    } catch (error) {
      console.warn("опрос не удался", error);
    } finally {
      running = false;
    }
  }

  const timer = setInterval(tick, intervalMs);
  const onVisibility = () => {
    if (document.visibilityState === "visible") tick();
  };
  document.addEventListener("visibilitychange", onVisibility);

  return {
    refresh: tick,
    stop() {
      stopped = true;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    },
  };
}
