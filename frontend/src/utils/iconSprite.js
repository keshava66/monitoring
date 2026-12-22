/*
 * Turns the icon files into <symbol>s for one sprite in the page. Drawn from it,
 * an icon is a plain vector shape in the text colour. As a CSS mask, the way they
 * were shown before, each one was first painted into an image of its own: five
 * times the work on a PC without a GPU.
 */

const KEEP_PAINT = /^\s*(none|transparent|currentColor|inherit|url\(.*\))\s*$/i;
const recolor = (value) => (KEEP_PAINT.test(value) ? value.trim() : 'currentColor');
const recolorCss = (css) => css.replace(/(^|;)\s*(fill|stroke)\s*:\s*([^;]+)/gi, (_, sep, prop, value) => `${sep}${prop}:${recolor(value)}`);
const PASSED_ON = ['fill', 'stroke', 'stroke-width', 'fill-rule', 'clip-rule', 'stroke-linecap', 'stroke-linejoin', 'opacity'];

function readAttrs(text) {
  const attrs = [];
  text.replace(/([\w:-]+)\s*=\s*"([^"]*)"/g, (_, name, value) => { attrs.push([name, value]); });
  return attrs;
}

const writeAttrs = (attrs) => attrs.map(([name, value]) => ` ${name}="${value}"`).join('');

/** One icon file as `<symbol id="{id}">`. Ids inside it get `{id}-` in front, so icons can't reach into each other. */
export function toSymbol(id, raw) {
  const svg = raw.replace(/<\?xml[\s\S]*?\?>|<!--[\s\S]*?-->/g, '');
  const open = svg.match(/<svg\b([^>]*)>/);
  if (!open) throw new Error(`${id}: not an SVG`);
  const root = new Map(readAttrs(open[1]));
  const viewBox = root.get('viewBox') || `0 0 ${parseFloat(root.get('width')) || 24} ${parseFloat(root.get('height')) || 24}`;
  let body = svg.slice(open.index + open[0].length, svg.lastIndexOf('</svg>'));

  // Class rules are written onto the elements: in a shared sprite one icon's
  // style sheet would apply to all the others.
  const rules = {};
  body = body.replace(/<style[^>]*>([\s\S]*?)<\/style>/g, (_, css) => {
    css.replace(/([^{}]+)\{([^}]*)\}/g, (__, selectors, decl) => {
      selectors.split(',').forEach((sel) => {
        const cls = sel.trim().match(/^\.([\w-]+)$/)?.[1];
        if (cls) rules[cls] = `${rules[cls] || ''}${decl.trim().replace(/;?$/, ';')}`;
      });
    });
    return '';
  });

  const local = (ref) => ref.replace(/url\(\s*#([^)\s]+)\s*\)/g, `url(#${id}-$1)`);
  body = body.replace(/<([a-zA-Z][\w:-]*)((?:\s+[\w:-]+\s*=\s*"[^"]*")*)\s*(\/?)>/g, (_, tag, text, closed) => {
    let style = '';
    const attrs = [];
    readAttrs(text).forEach(([name, value]) => {
      if (name === 'class') style += value.split(/\s+/).map((c) => rules[c] || '').join('');
      else if (name === 'style') style += value.replace(/;?\s*$/, ';');
      else if (name === 'id') attrs.push([name, `${id}-${value}`]);
      else if (name === 'href' || name === 'xlink:href') attrs.push(['href', value.startsWith('#') ? `#${id}-${value.slice(1)}` : value]);
      else if (name === 'fill' || name === 'stroke') attrs.push([name, local(recolor(value))]);
      else attrs.push([name, local(value)]);
    });
    style = local(recolorCss(style.replace(/enable-background:[^;]*;?/g, '')));
    if (style.replace(/[\s;]/g, '')) attrs.push(['style', style]);
    return `<${tag}${writeAttrs(attrs)}${closed ? '/' : ''}>`;
  });

  // What the file set on its outer <svg> (fill="none", say) holds for everything inside.
  const passed = PASSED_ON.filter((name) => root.has(name)).map((name) => [name, name === 'fill' || name === 'stroke' ? recolor(root.get(name)) : root.get(name)]);
  const inner = passed.length ? `<g${writeAttrs(passed)}>${body.trim()}</g>` : body.trim();
  return `<symbol id="${id}" viewBox="${viewBox}">${inner}</symbol>`;
}

/** The whole sprite: a hidden <svg> that the icons point into. */
export const toSprite = (files) => `<svg xmlns="http://www.w3.org/2000/svg" aria-hidden="true" style="position:absolute;width:0;height:0;overflow:hidden">${
  Object.entries(files).map(([id, raw]) => toSymbol(id, raw)).join('')}</svg>`;
