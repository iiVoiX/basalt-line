// the language files: each dictionary loads when its language is picked (web/i18n.js)
// extracted from index.html so the page stays CSP-clean (script-src 'self', no inline scripts)
window.BASALT_LOCALE_FILES = {
  en: { name: "English", src: "web/i18n-en.js" },
  ar: { name: "العربية", src: "web/i18n-ar.js" },
  es: { name: "Español", src: "web/i18n-es.js" },
  fr: { name: "Français", src: "web/i18n-fr.js" },
  hu: { name: "Magyar", src: "web/i18n-hu.js" },
  it: { name: "Italiano", src: "web/i18n-it.js" },
  ko: { name: "한국어", src: "web/i18n-ko.js" },
  ru: { name: "Русский", src: "web/i18n-ru.js" },
  tr: { name: "Türkçe", src: "web/i18n-tr.js" },
  zh: { name: "中文", src: "web/i18n-zh.js" },
};