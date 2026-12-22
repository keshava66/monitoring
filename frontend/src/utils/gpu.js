/*
 * Cloud PCs and remote desktops often have no GPU, so the CPU draws every pixel.
 * The app is built to be cheap there. The one effect that never is, blurring
 * what lies behind a dialog, waits until a real GPU has been seen.
 */
const KEY = 'rdi-monitoring:gpu';
const SOFTWARE = /swiftshader|llvmpipe|softpipe|software|basic render|warp/i;

function hasGpu() {
  try {
    const gl = document.createElement('canvas').getContext('webgl', { failIfMajorPerformanceCaveat: true });
    if (!gl) return false;
    const info = gl.getExtension('WEBGL_debug_renderer_info');
    const name = String(gl.getParameter(info ? info.UNMASKED_RENDERER_WEBGL : gl.RENDERER));
    gl.getExtension('WEBGL_lose_context')?.loseContext();
    return !SOFTWARE.test(name);
  } catch { return false; }
}

const apply = (on) => document.documentElement.classList.toggle('has-gpu', on);

/** Looks once per browser session, when the page has nothing better to do. */
export function detectGpu() {
  let known = null;
  try { known = sessionStorage.getItem(KEY); } catch { /* storage unavailable */ }
  if (known) { apply(known === '1'); return; }
  const look = () => {
    const on = hasGpu();
    try { sessionStorage.setItem(KEY, on ? '1' : '0'); } catch { /* storage unavailable */ }
    apply(on);
  };
  if (window.requestIdleCallback) window.requestIdleCallback(look, { timeout: 5000 });
  else setTimeout(look, 2000);
}
