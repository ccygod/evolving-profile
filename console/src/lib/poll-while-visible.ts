/**
 * 定时刷新，但只在页面可见时发请求；从隐藏切回可见时立刻补一次。
 * 返回停止函数。首次加载由调用方自己做。
 */
export function pollWhileVisible(run: () => unknown, intervalMs: number): () => void {
  let missed = false;
  const tick = () => {
    if (document.visibilityState !== "visible") { missed = true; return; }
    missed = false;
    void run();
  };
  const onShow = () => { if (missed && document.visibilityState === "visible") tick(); };
  const id = window.setInterval(tick, intervalMs);
  document.addEventListener("visibilitychange", onShow);
  return () => { window.clearInterval(id); document.removeEventListener("visibilitychange", onShow); };
}
