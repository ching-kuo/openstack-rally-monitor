/**
 * Custom theme assets: swap in themes/custom/ logo and favicon when present.
 */

// Whether a same-origin asset exists (a non-2xx or a network error is "no").
async function exists(url) {
  try {
    return (await fetch(url, { cache: "no-store" })).ok;
  } catch {
    return false;
  }
}

// index.html already points both elements at the default theme's files.
export async function resolveThemeAssets() {
  const assets = [
    { id: "brandLogo", attr: "src", customPath: "themes/custom/logo.svg" },
    { id: "favicon", attr: "href", customPath: "themes/custom/favicon.svg" },
  ];

  await Promise.all(
    assets.map(async ({ id, attr, customPath }) => {
      if (await exists(customPath)) document.getElementById(id).setAttribute(attr, customPath);
    }),
  );
}
