<script lang="ts">
  import { supportedLanguages, translateText, type AppLanguage, type AppLanguagePreference } from "../i18n";

  export let preference: AppLanguagePreference;
  export let effectiveLanguage: AppLanguage;
  export let changeLanguage: (preference: AppLanguagePreference) => void;
</script>

<label class="field-block">
  <span>Language</span>
  <select class="text-input" value={preference} on:change={(event) => changeLanguage(event.currentTarget.value as AppLanguagePreference)}>
    <option data-i18n-skip value="system">{translateText("System default", effectiveLanguage)}</option>
    {#each supportedLanguages as language (language.code)}
      <option data-i18n-skip lang={language.code} value={language.code}>{language.label}</option>
    {/each}
  </select>
</label>
