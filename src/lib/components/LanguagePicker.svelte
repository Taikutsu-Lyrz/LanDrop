<script context="module" lang="ts">
  let pickerCount = 0;
</script>

<script lang="ts">
  import Icon from "./Icon.svelte";
  import { supportedLanguages, type AppLanguage, type AppLanguagePreference } from "../i18n";

  export let preference: AppLanguagePreference;
  export let effectiveLanguage: AppLanguage;
  export let changeLanguage: (preference: AppLanguagePreference) => void;

  const groupName = `landrop-language-${++pickerCount}`;
  $: systemLanguageLabel = supportedLanguages.find(({ code }) => code === effectiveLanguage)?.label;
</script>

<fieldset class="language-picker">
  <legend>Language</legend>
  <div class="language-grid">
    <label class="language-option system-option">
      <input type="radio" name={groupName} value="system" checked={preference === "system"}
        on:change={() => changeLanguage("system")} />
      <span class="option-surface">
        <span class="system-icon"><Icon name="globe" size={18} /></span>
        <span class="option-label">
          <strong>System default</strong>
          {#if preference === "system" && systemLanguageLabel}
            <span class="system-language" data-i18n-skip lang={effectiveLanguage} dir="auto">{systemLanguageLabel}</span>
          {/if}
        </span>
        <span class="option-mark" aria-hidden="true"></span>
      </span>
    </label>

    {#each supportedLanguages as language (language.code)}
      <label class="language-option">
        <input type="radio" name={groupName} value={language.code} checked={preference === language.code}
          on:change={() => changeLanguage(language.code)} />
        <span class="option-surface">
          <span class="option-label" data-i18n-skip lang={language.code} dir="auto">{language.label}</span>
          <span class="option-mark" aria-hidden="true"></span>
        </span>
      </label>
    {/each}
  </div>
</fieldset>

<style>
  .language-picker { margin: 0; padding: 0; border: 0; min-inline-size: 0; }
  legend { margin-block-end: 8px; padding: 0; font-weight: 650; }
  .language-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 132px), 1fr));
    gap: 8px;
  }
  .system-option { grid-column: 1 / -1; }
  .language-option { position: relative; display: block; min-width: 0; cursor: pointer; }
  input { position: absolute; inline-size: 1px; block-size: 1px; opacity: 0; }
  .option-surface {
    display: flex;
    align-items: center;
    gap: 10px;
    min-block-size: 42px;
    height: 100%;
    padding: 8px 12px;
    border: 1px solid var(--border);
    border-radius: 12px;
    background: var(--panel-raised);
  }
  .system-option .option-surface { min-block-size: 56px; }
  .option-label { flex: 1; min-width: 0; overflow-wrap: anywhere; font-weight: 600; }
  .system-language { display: block; width: fit-content; color: var(--muted); font-size: .82em; font-weight: 400; }
  .system-icon {
    display: grid;
    place-items: center;
    flex: 0 0 30px;
    block-size: 30px;
    border-radius: 9px;
    background: var(--active-soft);
    color: var(--accent-strong);
  }
  .option-mark { flex: 0 0 15px; block-size: 15px; border: 1px solid var(--border-strong); border-radius: 50%; }
  .language-option:hover .option-surface { border-color: var(--border-strong); }
  input:checked + .option-surface { border-color: var(--accent-strong); background: var(--active-soft); }
  input:checked + .option-surface .option-mark {
    border: 4px solid var(--accent-strong);
    background: var(--panel);
  }
  input:focus-visible + .option-surface { outline: 2px solid var(--accent); outline-offset: 2px; }
  @media (forced-colors: active) {
    input:checked + .option-surface { border-color: Highlight; }
    input:checked + .option-surface .option-mark { border-color: Highlight; background: Canvas; }
  }
</style>
