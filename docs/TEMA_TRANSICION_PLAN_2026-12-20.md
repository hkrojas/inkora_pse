# Plan: simplificar la transición claro/oscuro (Inkora frontend)

Repo: inkora_pse, base main f5d64f3. Frontend React/Vite en `frontend/`.

## Diagnóstico (código actual)

- `frontend/src/context/ThemeContext.jsx`
  - `startThemeTransition(next, origin)` se ejecuta ANTES de `setThemeState`:
    - limpia 6 clases `theme-switching*` en `<html>`;
    - si existe `.app-dashboard-shell` (toda la app autenticada) pone `--theme-transition-color` con el color del tema ANTERIOR y añade `theme-switching theme-switching--operational`;
    - si no (login/registro, AuthBrandPanel) calcula `--theme-origin-x/y` desde el botón y añade `theme-switching--{next}`;
    - `void root.offsetWidth` → fuerza recálculo de estilos + layout síncrono de todo el documento;
    - `setTimeout` 240 ms (operativo) / 760 ms (auth) para quitar clases y variables.
  - Luego React confirma el cambio de `light`/`dark` en `<html>` en un `useEffect` → segundo recálculo completo de estilos.
  - `getOriginPoint()` solo existe para el wipe circular.
- `frontend/src/styles/tokens.css` (~líneas 370–420): `@keyframes ink-theme-wipe` (clip-path circle 0→150vmax, 520 ms, radial-gradient), `@keyframes ink-theme-settle` (opacity .9→0, 190 ms), y `html.theme-switching body::before` = capa fija a pantalla completa, z-index máximo, `will-change`.
- Hojas de estilo: `globals.css` ~20 000 líneas; 119 reglas con `transition` sobre background/color/border-color (10 con `transition: all`), 18 usos de `transition-colors`/`transition-all` en JSX, 11 `backdrop-filter: blur`, overlay de ruido opcional (`html.u-noise body::after`). Al cambiar tema todas esas transiciones de color se disparan a la vez (150–250 ms) bajo una capa semitransparente → repintado de toda la pantalla cada frame.
- Llamadores: `Sidebar.jsx:287` `toggleTheme(event)`, `AuthBrandPanel.jsx:37` `toggleTheme` (recibe el evento click), `ConfiguracionPage.jsx:346` `setTheme(opt.value, event)`, `ui/ThemeToggle.jsx:10` `setTheme(x, event)`. `LandingPage.jsx` tiene su propio estado de tema local (`data-theme` en `.landing-page`) → FUERA DE ALCANCE.

## Objetivo

Cambio de tema instantáneo (un solo recálculo, sin capa, sin animaciones de color por elemento), sin parpadeos ni estados intermedios mezclados.

## Diseño

1. **ThemeContext.jsx**
   - Eliminar `startThemeTransition`, `getOriginPoint`, `transitionTimeoutRef`, `mountedRef` (si deja de usarse) y el efecto de limpieza del timeout.
   - Nueva función interna `applyThemeClass(resolved)` que hace lo que hoy hace el `useEffect` (clases `light`/`dark`, `data-theme`, `meta[name=theme-color]`).
   - Supresión de transiciones durante el cambio:
     ```js
     function withTransitionsSuppressed(apply) {
       const root = document.documentElement;
       root.classList.add('theme-no-transition');
       apply();
       // forzar que el navegador aplique el nuevo tema SIN transiciones
       void window.getComputedStyle(root).color;
       requestAnimationFrame(() => requestAnimationFrame(() => root.classList.remove('theme-no-transition')));
     }
     ```
     (doble rAF para que el primer frame pintado ya tenga el tema nuevo antes de reactivar transiciones). Un solo recálculo forzado: la clase de supresión y la de tema se aplican juntas.
   - `toggleTheme`/`setTheme` aplican la clase de forma síncrona dentro del handler (envuelta en `withTransitionsSuppressed`) y además actualizan el estado React y localStorage. El `useEffect([resolvedTheme])` queda como respaldo idempotente (montaje inicial, cambio del tema del sistema con `theme === 'system'`) y no debe volver a disparar trabajo si la clase ya es la correcta.
   - Cambio de `prefers-color-scheme` del sistema con tema `system`: también usar `withTransitionsSuppressed`.
   - Mantener la firma pública `setTheme(next, origin?)` / `toggleTheme(origin?)` (el segundo argumento se ignora) para no tocar llamadores. Mantener el valor del contexto igual.
2. **tokens.css**
   - Borrar `@keyframes ink-theme-wipe`, `@keyframes ink-theme-settle` y todas las reglas `html.theme-switching*`.
   - Añadir:
     ```css
     html.theme-no-transition *,
     html.theme-no-transition *::before,
     html.theme-no-transition *::after {
       transition: none !important;
     }
     ```
     (solo `transition`, NO `animation`, para no reiniciar spinners/skeletons).
3. **No tocar**: las 119 transiciones de hover/focus existentes (siguen funcionando fuera del cambio de tema), LandingPage, colores de tokens.
4. **Opcional (no en este PR)**: fundido de ~150 ms con View Transitions API. Se decide después de que el usuario pruebe el cambio instantáneo.

## Pruebas

- Unit (Vitest, si existe infraestructura para contextos): toggle → `<html>` tiene `dark`, `data-theme="dark"`, localStorage `inkora-theme`=`dark`, `theme-no-transition` presente inmediatamente y ausente tras 2 rAF; ninguna clase `theme-switching*` ni variables `--theme-origin-*`/`--theme-transition-color`.
- E2E Playwright nuevo `frontend/e2e/theme-toggle.spec.js` (correr con `python scripts/run_e2e_local.py --spec frontend/e2e/theme-toggle.spec.js`): login, pulsar "Cambiar tema" en el sidebar, comprobar clase `dark` en `<html>` en el mismo tick, que no existe `body::before` con animación (getComputedStyle(body,'::before').content === 'none' o animationName === 'none'), que la clase de supresión desaparece, y que tras recargar persiste el tema. Repetir volviendo a claro. Probar también el toggle de Configuración (opciones claro/oscuro/sistema) y el de AuthBrandPanel (pantalla de login).
- `npm run build` y `npm run lint` (si existe) en `frontend/`.
- `prefers-reduced-motion`: sigue funcionando (no hay animación que desactivar).

## Riesgos

- Elementos que dependan de `transitionend` tras cambiar tema: buscar `transitionend` en `frontend/src`; si alguno se dispara por cambio de color, verificar.
- Charts/canvas que lean colores CSS en render (Recharts usa props): verificar dashboard visualmente en ambos temas.
- StrictMode doble efecto: el `useEffect` de respaldo debe ser idempotente.

## 5. Ajustes tras revisión con Neon High (REEMPLAZAN el punto 1 del diseño donde contradigan)

Hallazgos verificados por Neon: globals.css tiene 25 712 líneas, 172 declaraciones `transition:` y ~2 250 selectores `.dark`/`[data-theme='dark']`; no hay usos de `transitionend`, `theme-switching*`, `ink-theme-*` ni `--theme-*` fuera de ThemeContext/tokens.css; `ThemeToggle.jsx` no se importa en ningún sitio (dejarlo, solo mantener compatibilidad de firma). No hay Vitest/jsdom: los unit tests son `node --test src/lib/utils/*.test.js` (`npm run test`). Playwright precarga sesión autenticada (playwright.config.js ~58-65).

Diseño final:
1. **Una sola fuente de verdad: `useLayoutEffect([resolvedTheme])`.** Los handlers (`toggleTheme`, `setTheme`) NO tocan el DOM; solo actualizan estado y localStorage. El layout effect corre tras el commit y antes del paint, así `<html>` y los iconos/textos que dependen de `resolvedTheme` cambian en el mismo frame.
2. **Bug existente a corregir:** con `theme === 'system'`, el listener de `matchMedia` hace `setThemeState('system')`, que es un no-op en React. Añadir `const [systemTheme, setSystemTheme] = useState(getSystemTheme)`, actualizarlo en el listener (`e.matches ? 'dark' : 'light'`) y derivar `resolvedTheme = theme === 'system' ? systemTheme : theme`. `toggleTheme` debe usar el `resolvedTheme` actual.
3. **Supresión solo en cambios reales:** `prevResolvedRef` inicializado con el tema inicial; en el layout effect, si `prevResolvedRef.current === resolvedTheme` → solo aplicar clases (montaje / StrictMode doble efecto, sin supresión ni rAF). Si cambió: añadir `theme-no-transition` y las clases de tema en el mismo paso (sin `getComputedStyle` forzado), luego doble rAF para quitar la supresión.
4. **rAF robusto:** guardar IDs en un ref y cancelarlos antes de programar otros (doble clic rápido) y en unmount. Si `document.hidden`, no añadir `theme-no-transition` (rAF estaría pausado y la clase se quedaría pegada).
5. **Memoizar** el `value` del provider con `useMemo`.
6. **Lógica DOM pura extraída** a `frontend/src/lib/utils/themeDom.js` (p. ej. `applyThemeToRoot(root, resolved, metaEl)` y un helper de supresión que reciba `raf/cancelRaf/isHidden` inyectables) con tests `frontend/src/lib/utils/themeDom.test.js` usando `node --test` y objetos DOM falsos mínimos (sin añadir dependencias).
7. **CSS correcto** (los tres selectores prefijados):
   ```css
   html.theme-no-transition *,
   html.theme-no-transition *::before,
   html.theme-no-transition *::after { transition: none !important; }
   ```
8. Sin View Transitions en este cambio.

E2E `frontend/e2e/theme-toggle.spec.js`, además de lo previsto: (a) `theme='system'` + `page.emulateMedia({ colorScheme: 'dark' })` cambia `<html>` a dark y vuelve a light; (b) doble toggle rápido no deja `theme-no-transition` colgada; (c) AuthBrandPanel en `/login` con `test.use({ storageState: { cookies: [], origins: [] } })`; (d) no existe animación en `body::before` (`getComputedStyle(document.body, '::before').animationName === 'none'`); (e) persistencia tras recarga; (f) Configuración claro/oscuro/sistema.
Comandos: `npm run test`, `npm run lint`, `npm run build` en `frontend/` y `python scripts/run_e2e_local.py --spec frontend/e2e/theme-toggle.spec.js` desde la raíz.
