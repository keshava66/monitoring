/*
 * Cloud PCs and remote desktops often have no GPU, so the CPU draws every pixel.
 * The app is built to be cheap there. The one effect that never is, blurring
 * what lies behind a dialog, waits until a real GPU has been seen.
 */
const KEY = 'rdi-monitoring:gpu';
const SOFTWARE = /swiftshader|llvmpipe|softpipe|software|basic render|warp/i;

function hasGpu() {
  try {
    // A software renderer fails here: Chrome counts it as a major performance caveat.
    const gl = document.createElement('canvas').getContext('webgl', { failIfMajorPerformanceCaveat: true });
    if (!gl) return false;
    const info = gl.getExtension('WEBGL_debug_renderer_info');
    const name = String(gl.getParameter(info ? info.UNMASKED_RENDERER_WEBGL : gl.RENDERER));
    gl.getExtension('WEBGL_lose_context')?.loseContext();
    return !SOFTWARE.test(name);
  } catch { return false; }
}

const apply = (on) => document.documentElement.classList.toggle('has-gpu', on);

/**
 * The last answer on this device applies at once; the browser is asked again
 * when the page is idle (a GPU can come or go: after a driver crash Chrome
 * draws in software).
 */
export function detectGpu() {
  try { apply(localStorage.getItem(KEY) === '1'); } catch { /* storage blocked */ }
  const look = () => {
    const on = hasGpu();
    apply(on);
    try { localStorage.setItem(KEY, on ? '1' : '0'); } catch { /* storage blocked */ }
  };
  if (window.requestIdleCallback) window.requestIdleCallback(look, { timeout: 5000 });
  else setTimeout(look, 2000);
}
