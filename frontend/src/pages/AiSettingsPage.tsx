import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import {
  ApiError,
  apiAction,
  pageKey,
  usePage,
  type AssistantBudgetMeterData,
  type Fields,
} from '../api';
import { AssistantBudgetMeter } from '../components/AssistantBudgetMeter';
import type { components } from '../generated/api';
import { PageLoading } from './AdminShared';

type AiSettingsPagePayload = components['schemas']['AiSettingsPage'];
type AiSettingsDataPayload = components['schemas']['AiSettingsData'];
type AiCatalogProvider = components['schemas']['AiCatalogProvider'];
type AiCatalogModel = components['schemas']['AiCatalogModel'];
type AiConnectionTestResult = components['schemas']['AiConnectionTestResult'];

type BusyAction =
  | null
  | 'provider'
  | 'save_key'
  | 'delete_key'
  | 'consent'
  | 'budget'
  | 'step_cap'
  | 'model'
  | 'test';
type PendingFocus = null | 'api_key_input' | 'consent_button' | 'model_save_button';

const PREFERRED_PROVIDER_ORDER = ['openai', 'claude', 'gemini'] as const;

function indefiniteArticle(label: string): string {
  const first = label.trim().charAt(0).toLowerCase();
  return first === 'a' || first === 'e' || first === 'i' || first === 'o' || first === 'u'
    ? 'an'
    : 'a';
}

function customModelPlaceholder(providerId: string): string {
  if (providerId === 'claude') return 'For example, claude-haiku-5-5';
  if (providerId === 'gemini') return 'For example, gemini-4-neon';
  return 'For example, gpt-6-luna';
}

function orderedProviderIds(providers: Record<string, AiCatalogProvider> | undefined): string[] {
  if (!providers) return [];
  const present = new Set(Object.keys(providers));
  const ordered: string[] = [];
  for (const id of PREFERRED_PROVIDER_ORDER) {
    if (present.has(id)) {
      ordered.push(id);
      present.delete(id);
    }
  }
  for (const extra of Array.from(present).sort()) {
    ordered.push(extra);
  }
  return ordered;
}

function isAiSettingsPage(value: unknown): value is AiSettingsPagePayload {
  return (
    typeof value === 'object' &&
    value !== null &&
    'page' in value &&
    value.page === 'ai_settings' &&
    'data' in value &&
    typeof value.data === 'object' &&
    value.data !== null
  );
}

function safeHttpsUrl(raw: string | undefined): string {
  if (!raw) return '';
  try {
    const parsed = new URL(raw);
    return parsed.protocol === 'https:' ? parsed.toString() : '';
  } catch {
    return '';
  }
}

function formatIsoTimestamp(iso: string | null | undefined): string {
  if (!iso) return '';
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toLocaleString(undefined, {
    dateStyle: 'medium',
    timeStyle: 'short',
  });
}

function outcomeHeading(outcome: AiConnectionTestResult['outcome']): string {
  switch (outcome) {
    case 'ok':
      return 'Connection verified (non-billable)';
    case 'key_rejected':
      return 'API key rejected';
    case 'model_unavailable':
      return 'Selected model unavailable';
    case 'network_unavailable':
      return 'Network unavailable';
    case 'rate_limited':
      return 'Provider rate-limited the check';
    case 'timeout':
      return 'Connection check timed out';
    case 'not_configured':
      return 'No API key configured';
    default:
      return 'Connection check failed';
  }
}

function formatMaskedSuffix(lastFour: string | null | undefined): string {
  return lastFour ? `ending in ••••${lastFour}` : 'present';
}

function modelConfigSignature(data: AiSettingsDataPayload): string {
  return JSON.stringify({
    provider: data.assistant.provider,
    default_level: data.assistant.default_level,
    custom_model: data.assistant.custom_model ?? null,
  });
}

function budgetConfigSignature(data: AiSettingsDataPayload): string {
  return JSON.stringify({
    unavailable: data.budget.unavailable === true,
    accepted: data.budget.accepted,
    base_monthly_usd: data.budget.base_monthly_usd,
    timezone: data.budget.timezone,
  });
}

export function AiSettingsPage() {
  const location = useLocation();
  const address = location.pathname + location.search;
  const query = usePage();
  const queryClient = useQueryClient();

  const pageData: AiSettingsDataPayload | null = isAiSettingsPage(query.data)
    ? query.data.data
    : null;

  // Key form state (scoped to the active provider so unsaved keys can never leak across providers)
  const [keyDraft, setKeyDraft] = useState<{ provider: string; value: string }>({
    provider: '',
    value: '',
  });
  const [showKeyForProvider, setShowKeyForProvider] = useState<string | null>(null);
  const keyEditSeqRef = useRef(0);

  // Consent checkbox state (explicit opt-in required per provider each time turning on)
  const [consentCheckedForProvider, setConsentCheckedForProvider] = useState<string | null>(null);

  // Budget form state (tracks unsaved edits so clean controls refresh on background refetches)
  const [budgetFormDirty, setBudgetFormDirty] = useState(false);
  const budgetEditSeqRef = useRef(0);
  const lastSyncedBudgetRef = useRef<string | null>(null);
  const [monthlyUsdInput, setMonthlyUsdInput] = useState('10');
  const [budgetTimezoneInput, setBudgetTimezoneInput] = useState('UTC');
  const [budgetEditOpen, setBudgetEditOpen] = useState(false);

  // Tool-step cap form state
  const [stepCapDirty, setStepCapDirty] = useState(false);
  const stepCapEditSeqRef = useRef(0);
  const lastSyncedStepCapRef = useRef<number | null>(null);
  const [stepCapInput, setStepCapInput] = useState('8');

  // Model form state (tracks unsaved edits so clean controls refresh on background refetches)
  const [modelFormDirty, setModelFormDirty] = useState(false);
  const modelEditSeqRef = useRef(0);
  const lastSyncedModelRef = useRef<string | null>(null);
  const lastSyncedProviderRef = useRef<string | null>(null);
  const [selectedLevel, setSelectedLevel] = useState<'everyday' | 'careful'>('everyday');
  const [useCustomModel, setUseCustomModel] = useState(false);
  const [customOpen, setCustomOpen] = useState(false);
  const [customModelId, setCustomModelId] = useState('');
  const [customPricingMode, setCustomPricingMode] = useState<'per_million' | 'conservative_hold'>(
    'per_million',
  );
  const [customInputPrice, setCustomInputPrice] = useState('');
  const [customOutputPrice, setCustomOutputPrice] = useState('');
  const [acceptConservativeHold, setAcceptConservativeHold] = useState(false);

  // Request lifecycle, live-region announcements, and focus refs
  const [busyAction, setBusyAction] = useState<BusyAction>(null);
  const [meterBusy, setMeterBusy] = useState(false);
  const [budgetStateEpoch, setBudgetStateEpoch] = useState(0);
  const busyRef = useRef(false);
  const meterBusyRef = useRef(false);
  const budgetStateEpochRef = useRef(0);
  const lastMeterFromChildRef = useRef<AssistantBudgetMeterData | null>(null);
  const lastSeenBudgetRef = useRef<AssistantBudgetMeterData | null>(null);
  const requestIdRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(false);

  const [statusMessage, setStatusMessage] = useState('');
  const [thresholdMessage, setThresholdMessage] = useState('');
  const [errorMessage, setErrorMessage] = useState('');
  const statusTimerRef = useRef<number | null>(null);
  const alertTimerRef = useRef<number | null>(null);

  const [pendingFocus, setPendingFocus] = useState<PendingFocus>(null);
  const focusOriginRef = useRef<Element | null>(null);
  const apiKeyInputRef = useRef<HTMLInputElement | null>(null);
  const consentButtonRef = useRef<HTMLButtonElement | null>(null);
  const modelSaveButtonRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    document.title = 'AI assistant settings · The Reading Room';
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      if (statusTimerRef.current !== null) window.clearTimeout(statusTimerRef.current);
      if (alertTimerRef.current !== null) window.clearTimeout(alertTimerRef.current);
    };
  }, []);

  const syncModelFormFromData = useCallback((data: AiSettingsDataPayload) => {
    const level = data.assistant.default_level === 'careful' ? 'careful' : 'everyday';
    setSelectedLevel(level);
    const custom = data.assistant.custom_model;
    if (custom) {
      setUseCustomModel(true);
      setCustomOpen(true);
      setCustomModelId(custom.model_id);
      setCustomPricingMode(
        custom.pricing_mode === 'conservative_hold' ? 'conservative_hold' : 'per_million',
      );
      setCustomInputPrice(custom.input_usd_per_million ?? '');
      setCustomOutputPrice(custom.output_usd_per_million ?? '');
      setAcceptConservativeHold(custom.conservative_hold_accepted === true);
    } else {
      setUseCustomModel(false);
      setCustomModelId('');
      setCustomPricingMode('per_million');
      setCustomInputPrice('');
      setCustomOutputPrice('');
      setAcceptConservativeHold(false);
    }
    lastSyncedModelRef.current = modelConfigSignature(data);
    lastSyncedProviderRef.current = data.assistant.provider || 'openai';
    setModelFormDirty(false);
  }, []);

  const syncBudgetFormFromData = useCallback((data: AiSettingsDataPayload) => {
    setMonthlyUsdInput(data.budget.base_monthly_usd || data.budget.suggested_monthly_usd || '10');
    setBudgetTimezoneInput(data.budget.timezone || 'UTC');
    lastSyncedBudgetRef.current = budgetConfigSignature(data);
    setBudgetFormDirty(false);
  }, []);

  const syncStepCapFromData = useCallback((data: AiSettingsDataPayload) => {
    setStepCapInput(String(data.budget.tool_step_cap));
    lastSyncedStepCapRef.current = data.budget.tool_step_cap;
    setStepCapDirty(false);
  }, []);

  const serverModelSignature = pageData ? modelConfigSignature(pageData) : null;
  const activeServerProvider = pageData ? pageData.assistant.provider || 'openai' : null;
  const serverBudgetSignature =
    pageData && !pageData.budget.unavailable ? budgetConfigSignature(pageData) : null;
  const serverStepCap =
    pageData && !pageData.budget.unavailable ? pageData.budget.tool_step_cap : null;

  useEffect(() => {
    if (!pageData || serverModelSignature === null || activeServerProvider === null) return;
    const providerChanged =
      lastSyncedProviderRef.current !== null &&
      lastSyncedProviderRef.current !== activeServerProvider;
    if (modelFormDirty && !providerChanged) return;
    if (lastSyncedModelRef.current === serverModelSignature) return;
    syncModelFormFromData(pageData);
  }, [pageData, modelFormDirty, serverModelSignature, activeServerProvider, syncModelFormFromData]);

  useEffect(() => {
    if (activeServerProvider === null) return;
    setKeyDraft((prev) =>
      prev.provider && prev.provider !== activeServerProvider ? { provider: '', value: '' } : prev,
    );
    setShowKeyForProvider((prev) => (prev && prev !== activeServerProvider ? null : prev));
    setConsentCheckedForProvider((prev) => (prev && prev !== activeServerProvider ? null : prev));
  }, [activeServerProvider]);

  useEffect(() => {
    if (!pageData || serverBudgetSignature === null) return;
    if (budgetFormDirty) return;
    if (lastSyncedBudgetRef.current === serverBudgetSignature) return;
    syncBudgetFormFromData(pageData);
  }, [pageData, budgetFormDirty, serverBudgetSignature, syncBudgetFormFromData]);

  useEffect(() => {
    if (!pageData || serverStepCap === null) return;
    if (stepCapDirty) return;
    if (lastSyncedStepCapRef.current === serverStepCap) return;
    syncStepCapFromData(pageData);
  }, [pageData, stepCapDirty, serverStepCap, syncStepCapFromData]);

  useEffect(() => {
    if (!pendingFocus) return;
    const target = pendingFocus;
    setPendingFocus(null);
    // Only transfer focus if the user has not already moved focus elsewhere.
    const active = document.activeElement;
    const focusDropped =
      active === null || active === document.body || active === focusOriginRef.current;
    focusOriginRef.current = null;
    if (!focusDropped) return;
    if (target === 'api_key_input') apiKeyInputRef.current?.focus();
    else if (target === 'consent_button') consentButtonRef.current?.focus();
    else if (target === 'model_save_button') modelSaveButtonRef.current?.focus();
  }, [pendingFocus, pageData]);

  const announceStatus = useCallback((message: string) => {
    if (statusTimerRef.current !== null) window.clearTimeout(statusTimerRef.current);
    setStatusMessage('');
    setThresholdMessage('');
    if (!message) return;
    if (alertTimerRef.current !== null) window.clearTimeout(alertTimerRef.current);
    setErrorMessage('');
    statusTimerRef.current = window.setTimeout(() => {
      if (mountedRef.current) setStatusMessage(message);
    }, 20);
  }, []);

  const announceThreshold = useCallback((message: string) => {
    if (statusTimerRef.current !== null) window.clearTimeout(statusTimerRef.current);
    setStatusMessage('');
    setThresholdMessage('');
    if (!message) return;
    if (alertTimerRef.current !== null) window.clearTimeout(alertTimerRef.current);
    setErrorMessage('');
    statusTimerRef.current = window.setTimeout(() => {
      if (mountedRef.current) setThresholdMessage(message);
    }, 20);
  }, []);

  const announceError = useCallback((message: string) => {
    if (alertTimerRef.current !== null) window.clearTimeout(alertTimerRef.current);
    setErrorMessage('');
    if (!message) return;
    if (statusTimerRef.current !== null) window.clearTimeout(statusTimerRef.current);
    setStatusMessage('');
    setThresholdMessage('');
    alertTimerRef.current = window.setTimeout(() => {
      if (mountedRef.current) setErrorMessage(message);
    }, 20);
  }, []);

  useEffect(() => {
    const nextBudget = pageData?.budget ?? null;
    if (!nextBudget) return;
    if (lastSeenBudgetRef.current === null) {
      lastSeenBudgetRef.current = nextBudget;
      return;
    }
    if (nextBudget === lastSeenBudgetRef.current) return;
    lastSeenBudgetRef.current = nextBudget;
    if (nextBudget === lastMeterFromChildRef.current) return;
    // External/page-level budget update (save or background refetch): advance epoch so any
    // older in-flight meter refresh or raise response can never overwrite newer saved state.
    budgetStateEpochRef.current += 1;
    setBudgetStateEpoch(budgetStateEpochRef.current);
    if (meterBusyRef.current) {
      meterBusyRef.current = false;
      setMeterBusy(false);
    }
  }, [pageData?.budget]);

  const handleMeterBusyChange = useCallback((nextBusy: boolean) => {
    meterBusyRef.current = nextBusy;
    setMeterBusy(nextBusy);
  }, []);

  const handleMeterUpdated = useCallback(
    (nextMeter: AssistantBudgetMeterData) => {
      lastMeterFromChildRef.current = nextMeter;
      queryClient.setQueryData(pageKey(address), (current: unknown) => {
        if (!isAiSettingsPage(current)) return current;
        return {
          ...current,
          data: {
            ...current.data,
            budget: nextMeter,
          },
        };
      });
    },
    [address, queryClient],
  );

  async function submitAction(
    actionKind: Exclude<BusyAction, null>,
    path: string,
    fields: Fields,
    options?: {
      onSuccess?: (data: AiSettingsDataPayload) => void;
      onError?: () => void;
      focusAfter?: PendingFocus;
    },
  ) {
    if (busyRef.current || meterBusyRef.current) return;
    busyRef.current = true;
    setBusyAction(actionKind);
    budgetStateEpochRef.current += 1;
    setBudgetStateEpoch(budgetStateEpochRef.current);
    announceStatus('');
    announceError('');
    focusOriginRef.current = document.activeElement;

    const controller = new AbortController();
    abortRef.current?.abort();
    abortRef.current = controller;
    const myRequestId = ++requestIdRef.current;

    try {
      const response = await apiAction(path, fields, controller.signal);
      if (!mountedRef.current || requestIdRef.current !== myRequestId) return;
      if (isAiSettingsPage(response)) {
        queryClient.setQueryData(pageKey(address), response);
        const nextData = response.data;
        if (nextData.error) {
          announceError(nextData.error);
        } else if (nextData.message) {
          announceStatus(nextData.message);
        } else if (nextData.test_result) {
          if (nextData.test_result.ok) {
            announceStatus(nextData.test_result.message);
          } else {
            announceError(nextData.test_result.message);
          }
        }
        options?.onSuccess?.(nextData);
        if (options?.focusAfter) {
          setPendingFocus(options.focusAfter);
        }
      }
    } catch (error) {
      if (!mountedRef.current || requestIdRef.current !== myRequestId) return;
      if (error instanceof DOMException && error.name === 'AbortError') return;
      if (error instanceof ApiError && isAiSettingsPage(error.page)) {
        queryClient.setQueryData(pageKey(address), error.page);
      }
      options?.onError?.();
      announceError(error instanceof Error ? error.message : String(error));
    } finally {
      if (requestIdRef.current === myRequestId) {
        busyRef.current = false;
        if (mountedRef.current) setBusyAction(null);
      }
    }
  }

  if (!pageData) return <PageLoading query={query} />;

  const {
    assistant,
    active_model: activeModel,
    credential,
    catalog,
    budget,
    test_result: testResult,
  } = pageData;
  const providerId = assistant.provider || 'openai';
  const providerInfo: AiCatalogProvider | undefined = catalog.providers?.[providerId];
  const providerName = providerInfo?.display_name || 'OpenAI';
  const providerArticle = indefiniteArticle(providerName);
  const providerIds = orderedProviderIds(catalog.providers);
  const everydayModel: AiCatalogModel | undefined = providerInfo?.levels?.everyday;
  const carefulModel: AiCatalogModel | undefined = providerInfo?.levels?.careful;
  const carefulCostNote =
    providerInfo?.careful_cost_note ||
    (providerInfo?.careful_relative_cost_multiple
      ? `about ${providerInfo.careful_relative_cost_multiple}× the cost per message`
      : null);
  const dataTermsUrl = safeHttpsUrl(providerInfo?.data_use_terms_url);
  const pricingUrl = safeHttpsUrl(providerInfo?.pricing_url);
  const defaultHoldUsd = catalog.custom_model_default_hold_usd || '0.50';
  const isBusy = busyAction !== null || meterBusy;
  const isSwitchingProvider = busyAction === 'provider';
  const apiKeyInput = keyDraft.provider === providerId ? keyDraft.value : '';
  const showKey = showKeyForProvider === providerId;
  const consentChecked = consentCheckedForProvider === providerId;

  function markModelFormDirty() {
    modelEditSeqRef.current += 1;
    setModelFormDirty(true);
  }

  function handleSwitchProvider(nextProviderId: string) {
    if (nextProviderId === providerId) return;
    void submitAction(
      'provider',
      '/settings/ai/model',
      {
        provider: nextProviderId,
        default_level: assistant.default_level || 'everyday',
        use_custom_model: 'false',
      },
      {
        onSuccess: (nextData) => {
          setKeyDraft({ provider: '', value: '' });
          setShowKeyForProvider(null);
          setConsentCheckedForProvider(null);
          syncModelFormFromData(nextData);
        },
      },
    );
  }

  function markBudgetFormDirty() {
    budgetEditSeqRef.current += 1;
    setBudgetFormDirty(true);
  }

  function markStepCapDirty() {
    stepCapEditSeqRef.current += 1;
    setStepCapDirty(true);
  }

  function handleSaveKey(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const submittedProvider = providerId;
    const submittedKeySeq = keyEditSeqRef.current;
    void submitAction(
      'save_key',
      '/settings/ai/key',
      {
        provider: submittedProvider,
        api_key: apiKeyInput,
      },
      {
        onSuccess: (nextData) => {
          const nextProvider = nextData.assistant.provider || 'openai';
          if (keyEditSeqRef.current === submittedKeySeq || nextProvider !== submittedProvider) {
            setKeyDraft({ provider: '', value: '' });
            setShowKeyForProvider(null);
          }
        },
      },
    );
  }

  function handleDeleteKey() {
    void submitAction(
      'delete_key',
      '/settings/ai/key/delete',
      { provider: providerId },
      { focusAfter: 'api_key_input' },
    );
  }

  function handleConsentToggle(nextEnabled: boolean) {
    if (nextEnabled && !consentChecked) {
      announceError('Check the confirmation box before turning the AI assistant on.');
      return;
    }
    const fields: Fields = {
      enabled: nextEnabled ? 'true' : 'false',
      consent_acknowledged: nextEnabled && consentChecked ? 'true' : 'false',
      consent_evidence: nextEnabled
        ? 'Explicitly enabled in Reading Room AI assistant settings'
        : 'Explicitly disabled in Reading Room AI assistant settings',
    };
    if (nextEnabled) {
      fields.expected_provider = providerId;
    }
    void submitAction('consent', '/settings/ai/consent', fields, {
      onSuccess: () => {
        setConsentCheckedForProvider(null);
      },
      onError: () => {
        if (nextEnabled) {
          setConsentCheckedForProvider(null);
        }
      },
      focusAfter: 'consent_button',
    });
  }

  function handleSaveBudget(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const submittedBudgetSeq = budgetEditSeqRef.current;
    void submitAction(
      'budget',
      '/settings/ai/budget',
      {
        monthly_usd: monthlyUsdInput,
        timezone: budgetTimezoneInput,
        approval_evidence: budget.accepted
          ? 'Explicitly updated AI assistant monthly budget in Reading Room settings'
          : 'Explicitly accepted AI assistant monthly budget in Reading Room settings',
      },
      {
        onSuccess: (nextData) => {
          if (budgetEditSeqRef.current === submittedBudgetSeq) {
            syncBudgetFormFromData(nextData);
            setBudgetEditOpen(false);
          } else {
            lastSyncedBudgetRef.current = budgetConfigSignature(nextData);
          }
        },
      },
    );
  }

  function handleSaveStepCap(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const submittedStepCapSeq = stepCapEditSeqRef.current;
    void submitAction(
      'step_cap',
      '/settings/ai/step-cap',
      {
        tool_step_cap: stepCapInput,
      },
      {
        onSuccess: (nextData) => {
          if (stepCapEditSeqRef.current === submittedStepCapSeq) {
            syncStepCapFromData(nextData);
          } else {
            lastSyncedStepCapRef.current = nextData.budget.tool_step_cap;
          }
        },
      },
    );
  }

  function handleSaveModel(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const submittedModelSeq = modelEditSeqRef.current;
    void submitAction(
      'model',
      '/settings/ai/model',
      {
        provider: providerId,
        default_level: selectedLevel,
        use_custom_model: useCustomModel ? 'true' : 'false',
        custom_model_id: useCustomModel ? customModelId : '',
        custom_pricing_mode: useCustomModel ? customPricingMode : '',
        custom_input_usd_per_million:
          useCustomModel && customPricingMode === 'per_million' ? customInputPrice : '',
        custom_output_usd_per_million:
          useCustomModel && customPricingMode === 'per_million' ? customOutputPrice : '',
        accept_conservative_hold:
          useCustomModel && customPricingMode === 'conservative_hold' && acceptConservativeHold
            ? 'true'
            : 'false',
      },
      {
        onSuccess: (nextData) => {
          if (modelEditSeqRef.current === submittedModelSeq) {
            syncModelFormFromData(nextData);
          } else {
            lastSyncedModelRef.current = modelConfigSignature(nextData);
          }
        },
      },
    );
  }

  function handleSwitchToSuggestedLevel(suggestedLevel: string) {
    const normalized = suggestedLevel === 'careful' ? 'careful' : 'everyday';
    const submittedModelSeq = modelEditSeqRef.current;
    void submitAction(
      'model',
      '/settings/ai/model',
      {
        provider: providerId,
        default_level: normalized,
        use_custom_model: 'false',
      },
      {
        onSuccess: (nextData) => {
          if (modelEditSeqRef.current === submittedModelSeq) {
            syncModelFormFromData(nextData);
          } else {
            lastSyncedModelRef.current = modelConfigSignature(nextData);
          }
        },
        focusAfter: 'model_save_button',
      },
    );
  }

  function handleTestConnection() {
    void submitAction('test', '/settings/ai/test', {});
  }

  const keySummary = credential.present
    ? `${credential.active_source_label} (${formatMaskedSuffix(credential.last_four)})`
    : credential.keychain_error
      ? credential.active_source_label || 'macOS Keychain unavailable'
      : 'Not configured';

  const activeModelSummary = activeModel.is_custom
    ? `Custom model — ${activeModel.model_id}`
    : `${activeModel.level_label} — ${activeModel.display_name} (${activeModel.model_id})${
        activeModel.level === 'careful' && carefulCostNote ? ` · ${carefulCostNote}` : ''
      }`;

  return (
    <div className="ai-settings-page">
      <section className="page-intro">
        <p className="eyebrow">Optional in-app assistant</p>
        <h1>AI assistant settings.</h1>
        <p className="lede">
          Connect your own OpenAI, Claude, or Gemini API key, accept a separate monthly assistant
          budget, and choose Everyday or Careful model levels. Reading, exact search, and manual
          citation work stay available without any API key or spending limit.
        </p>
        <p className="hint">
          {pageData.chat_available ? (
            <>
              Private chat is available for plain conversation once setup is complete.{' '}
              <Link to="/chat">Open Private chat</Link>. Completing setup here verifies your key,
              records your separate monthly budget, and sets your tool-step limit without spending
              money.
            </>
          ) : (
            <>
              In-app chat arrives in a later update. Completing setup here verifies your key,
              records your separate monthly budget, and sets your tool-step limit without spending
              money.
            </>
          )}
        </p>
      </section>

      <div className="live-region" role="status" aria-live="polite" aria-atomic="true">
        {statusMessage && <div className="notice">{statusMessage}</div>}
        {thresholdMessage && <div className="notice">{thresholdMessage}</div>}
      </div>
      <div className="live-region" role="alert" aria-atomic="true">
        {errorMessage && <div className="notice review-error">{errorMessage}</div>}
      </div>

      <section className="status-panel ai-settings-section" aria-labelledby="ai-status-heading">
        <h2 id="ai-status-heading">Current status</h2>
        <dl className="metadata-grid">
          <div>
            <dt>Assistant permission</dt>
            <dd>{assistant.state_label || (assistant.enabled ? 'Enabled' : 'Off')}</dd>
          </div>
          <div>
            <dt>Assistant monthly budget</dt>
            <dd>{budget.summary_text}</dd>
          </div>
          <div>
            <dt>Provider</dt>
            <dd>{providerInfo?.display_name || 'OpenAI'}</dd>
          </div>
          <div>
            <dt>Active key source</dt>
            <dd>{keySummary}</dd>
          </div>
          <div>
            <dt>Selected model</dt>
            <dd>{activeModelSummary}</dd>
          </div>
          <div>
            <dt>Tool-step cap</dt>
            <dd>
              {budget.unavailable
                ? 'Unavailable'
                : `${budget.tool_step_cap} ${budget.tool_step_cap === 1 ? 'step' : 'steps'} per question`}
            </dd>
          </div>
        </dl>
      </section>

      <section className="status-panel ai-settings-section" aria-labelledby="ai-budget-heading">
        <h2 id="ai-budget-heading">Assistant monthly budget and meter</h2>
        <p>
          Assistant requests use a <strong>separate monthly budget</strong>, distinct from your
          semantic search and metadata review budget. Each request conservatively reserves its
          estimated cost before sending, settles to actual provider usage afterward, and keeps
          uncertain timeout holds so nothing is replayed silently.
        </p>

        <AssistantBudgetMeter
          meter={budget}
          busy={busyAction !== null}
          stateEpoch={budgetStateEpoch}
          onBusyChange={handleMeterBusyChange}
          onMeterUpdated={handleMeterUpdated}
          onActionStatus={announceStatus}
          onActionError={announceError}
          onThresholdAnnouncement={announceThreshold}
        />

        {budget.unavailable ? (
          <p className="hint">
            Budget changes wait until the assistant budget configuration and cost ledger can be read
            again. Turning the assistant off or deleting saved API keys below remains available.
          </p>
        ) : !budget.accepted ? (
          <form className="ai-settings-form" onSubmit={handleSaveBudget} noValidate>
            <p className="hint">
              Setup suggests <strong>${budget.suggested_monthly_usd} per month</strong>. Accept this
              suggestion or enter another amount below. Nothing spends or raises automatically.
            </p>
            <div className="ai-price-grid">
              <div className="ai-field">
                <label htmlFor="ai-budget-monthly-usd">Assistant monthly limit (USD)</label>
                <input
                  id="ai-budget-monthly-usd"
                  name="monthly_usd"
                  type="text"
                  inputMode="decimal"
                  value={monthlyUsdInput}
                  onChange={(event) => {
                    setMonthlyUsdInput(event.target.value);
                    markBudgetFormDirty();
                  }}
                />
              </div>
              <div className="ai-field">
                <label htmlFor="ai-budget-timezone">Accounting timezone (IANA)</label>
                <input
                  id="ai-budget-timezone"
                  name="timezone"
                  type="text"
                  value={budgetTimezoneInput}
                  onChange={(event) => {
                    setBudgetTimezoneInput(event.target.value);
                    markBudgetFormDirty();
                  }}
                  placeholder="America/Chicago"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                />
              </div>
            </div>
            <p className="hint">
              Monthly totals reset on the first day of the calendar month in your saved accounting
              timezone. This is a per-library limit, not a provider-enforced billing cap.
            </p>
            <div className="ai-button-row">
              <button type="submit" aria-disabled={isBusy || undefined}>
                {busyAction === 'budget' ? 'Accepting budget…' : 'Accept assistant monthly budget'}
              </button>
            </div>
          </form>
        ) : (
          <details
            className="ai-advanced-disclosure ai-budget-edit"
            open={budgetEditOpen}
            onToggle={(event) => setBudgetEditOpen(event.currentTarget.open)}
          >
            <summary>Change ongoing monthly budget or accounting timezone</summary>
            <form className="ai-settings-form" onSubmit={handleSaveBudget} noValidate>
              <p className="hint">
                Editing this amount changes your base monthly limit for this and future months. Use{' '}
                <strong>Raise this month’s limit</strong> above for a one-month increase.
              </p>
              <div className="ai-price-grid">
                <div className="ai-field">
                  <label htmlFor="ai-budget-monthly-usd">Ongoing monthly limit (USD)</label>
                  <input
                    id="ai-budget-monthly-usd"
                    name="monthly_usd"
                    type="text"
                    inputMode="decimal"
                    value={monthlyUsdInput}
                    onChange={(event) => {
                      setMonthlyUsdInput(event.target.value);
                      markBudgetFormDirty();
                    }}
                  />
                </div>
                <div className="ai-field">
                  <label htmlFor="ai-budget-timezone">Accounting timezone (IANA)</label>
                  <input
                    id="ai-budget-timezone"
                    name="timezone"
                    type="text"
                    value={budgetTimezoneInput}
                    onChange={(event) => {
                      setBudgetTimezoneInput(event.target.value);
                      markBudgetFormDirty();
                    }}
                    placeholder="America/Chicago"
                    autoCapitalize="none"
                    autoCorrect="off"
                    spellCheck={false}
                  />
                </div>
              </div>
              <div className="ai-button-row">
                <button type="submit" className="secondary" aria-disabled={isBusy || undefined}>
                  {busyAction === 'budget' ? 'Saving budget…' : 'Save monthly budget'}
                </button>
              </div>
            </form>
          </details>
        )}
      </section>

      <section className="status-panel ai-settings-section" aria-labelledby="ai-key-heading">
        <h2 id="ai-key-heading">Provider and API key</h2>
        {providerIds.length > 1 && (
          <div className="ai-provider-picker">
            <p className="ai-field-label" id="ai-provider-group-label">
              Choose provider
            </p>
            <div
              className="ai-provider-group"
              role="group"
              aria-labelledby="ai-provider-group-label"
            >
              {providerIds.map((pid) => {
                const info = catalog.providers?.[pid];
                if (!info) return null;
                const isSelected = pid === providerId;
                const everydayName = info.levels?.everyday?.display_name ?? '';
                const carefulName = info.levels?.careful?.display_name ?? '';
                const modelPreview =
                  everydayName && carefulName ? `${everydayName} · ${carefulName}` : '';
                return (
                  <button
                    key={pid}
                    type="button"
                    className={`ai-provider-btn${isSelected ? ' ai-provider-btn-active' : ''}`}
                    aria-pressed={isSelected}
                    aria-disabled={isBusy || undefined}
                    onClick={() => handleSwitchProvider(pid)}
                  >
                    <span className="ai-provider-btn-name">{info.display_name}</span>
                    {modelPreview && <span className="ai-provider-btn-models">{modelPreview}</span>}
                  </button>
                );
              })}
            </div>
            <p className="hint">
              One Keychain entry is stored per provider. Switching providers turns the assistant off
              until you review the new provider’s terms and turn it back on.
            </p>
          </div>
        )}
        <div className="notice ai-warning-box">
          <p>
            <strong>API billing vs. consumer chat subscriptions:</strong>{' '}
            {providerInfo?.billing_note ||
              'API billing is pay-as-you-go and separate from a consumer chat subscription.'}{' '}
            A consumer ChatGPT Plus, Claude Pro, or Gemini subscription does not pay for API key
            requests; API usage is billed per token on your provider developer account.
          </p>
          <p>
            {providerInfo?.free_tier_training_warning ||
              'Some free API tiers may use requests to train models. Review your provider’s data-use terms before sending notes or drafts.'}{' '}
            {dataTermsUrl && (
              <a href={dataTermsUrl} target="_blank" rel="noopener noreferrer">
                Read {providerName}’s data-use terms (opens in a new tab)
              </a>
            )}
          </p>
        </div>

        <div className="ai-credential-summary">
          <h3>Active credential source</h3>
          <p>
            <strong>Active source:</strong> {keySummary}.
          </p>
          {credential.keychain_present && credential.fallback_present && (
            <p className="hint">
              macOS Keychain takes priority. Your fallback ({credential.fallback_source_label},{' '}
              {formatMaskedSuffix(credential.fallback_last_four)}) remains configured if you delete
              the Keychain key.
            </p>
          )}
          {credential.keychain_error && credential.fallback_present && (
            <p className="hint">
              A fallback ({credential.fallback_source_label},{' '}
              {formatMaskedSuffix(credential.fallback_last_four)}) is configured, but Reading Room
              does not switch to it automatically while macOS Keychain cannot be read. Unlock
              Keychain and retry.
            </p>
          )}
          {!credential.keychain_present &&
            !credential.keychain_error &&
            credential.fallback_present && (
              <p className="hint">
                Using the power-user fallback ({credential.fallback_source_label}). Saving a key to
                macOS Keychain below will become the active source.
              </p>
            )}
          {!credential.keychain_available && (
            <p className="notice">
              macOS Keychain is not available on this system. Use the{' '}
              <code>{providerInfo?.env_var || 'OPENAI_API_KEY'}</code> environment variable
              {providerInfo?.env_file_var && providerInfo?.config_env_file_key ? (
                <>
                  {' '}
                  or a private credential file referenced by{' '}
                  <code>{providerInfo.env_file_var}</code> /{' '}
                  <code>{providerInfo.config_env_file_key}</code>
                </>
              ) : null}
              .
            </p>
          )}
          {credential.keychain_error && (
            <p className="notice review-error">{credential.keychain_error}</p>
          )}
          {credential.fallback_error && (
            <p className="notice review-error">{credential.fallback_error}</p>
          )}
        </div>

        <form className="ai-settings-form" onSubmit={handleSaveKey} noValidate>
          <div className="ai-field">
            <label htmlFor="ai-api-key">
              {credential.keychain_present
                ? `Replace ${providerName} API key in macOS Keychain`
                : `${providerName} API key`}
            </label>
            <input
              ref={apiKeyInputRef}
              id="ai-api-key"
              name="api_key"
              type={showKey ? 'text' : 'password'}
              autoComplete="off"
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
              value={apiKeyInput}
              onChange={(event) => {
                keyEditSeqRef.current += 1;
                setKeyDraft({ provider: providerId, value: event.target.value });
              }}
              aria-describedby="ai-api-key-help"
              disabled={!credential.keychain_available || isSwitchingProvider}
            />
            <p id="ai-api-key-help" className="hint">
              Stored in your macOS Keychain (one entry for {providerName}). After saving, Reading
              Room shows only the last four characters and never writes your key to logs, exports,
              work records, or configuration files.
            </p>
          </div>

          <div className="ai-checkbox-row">
            <input
              id="ai-show-key"
              type="checkbox"
              checked={showKey}
              onChange={(event) => {
                keyEditSeqRef.current += 1;
                setShowKeyForProvider(event.target.checked ? providerId : null);
              }}
              disabled={!credential.keychain_available || isSwitchingProvider}
            />
            <label htmlFor="ai-show-key">Show key while typing</label>
          </div>

          <div className="ai-button-row">
            <button
              type="submit"
              aria-disabled={isBusy || !credential.keychain_available || undefined}
              disabled={!credential.keychain_available}
            >
              {busyAction === 'save_key'
                ? 'Saving key…'
                : credential.keychain_present
                  ? 'Replace saved key'
                  : 'Save key to Keychain'}
            </button>

            {credential.keychain_present && (
              <button
                type="button"
                className="secondary"
                aria-disabled={isBusy || undefined}
                onClick={handleDeleteKey}
              >
                {busyAction === 'delete_key' ? 'Removing key…' : 'Delete saved Keychain key'}
              </button>
            )}
          </div>
        </form>
      </section>

      <section className="status-panel ai-settings-section" aria-labelledby="ai-consent-heading">
        <h2 id="ai-consent-heading">Assistant permission</h2>
        <p>
          A saved API key makes the assistant <strong>ready</strong>, not <strong>allowed</strong>.
          Turning the assistant on is a separate recorded choice. Turning it off stops all assistant
          requests immediately while keeping your saved key.
        </p>

        {assistant.enabled ? (
          <div className="ai-consent-box">
            <p>
              <strong>Status:</strong> Assistant is turned on.
              {assistant.consent_recorded_at && (
                <> Consent recorded on {formatIsoTimestamp(assistant.consent_recorded_at)}.</>
              )}
            </p>
            {!credential.present && (
              <p className="notice review-error">
                No API key is currently active. Add a key above before using the assistant.
              </p>
            )}
            {budget.unavailable ? (
              <p className="hint">
                Assistant requests are blocked while the assistant budget configuration or cost
                ledger is unavailable. You can still turn the assistant off below.
              </p>
            ) : (
              !budget.accepted && (
                <p className="hint">
                  Accept the separate assistant monthly budget above before sending assistant
                  requests.
                </p>
              )
            )}
            <div className="ai-button-row">
              <button
                ref={consentButtonRef}
                type="button"
                className="secondary"
                aria-disabled={isBusy || undefined}
                onClick={() => handleConsentToggle(false)}
              >
                {busyAction === 'consent' ? 'Turning off…' : 'Turn assistant off'}
              </button>
            </div>
          </div>
        ) : (
          <div className="ai-consent-box">
            <p>
              <strong>Status:</strong> Assistant is turned off.
              {assistant.disabled_at && (
                <> Turned off on {formatIsoTimestamp(assistant.disabled_at)}.</>
              )}
            </p>
            {!credential.present && (
              <p className="hint">
                Add {providerArticle} {providerName} API key above (or configure an environment
                fallback) first, then turn the assistant on here.
              </p>
            )}
            <div className="ai-checkbox-row">
              <input
                id="ai-consent-ack"
                type="checkbox"
                checked={consentChecked}
                onChange={(event) =>
                  setConsentCheckedForProvider(event.target.checked ? providerId : null)
                }
                disabled={isSwitchingProvider}
              />
              <label htmlFor="ai-consent-ack">
                I want to turn on the optional in-app AI assistant using my own {providerName} API
                key, and I understand API billing and data-use terms are governed by my provider
                account.
              </label>
            </div>
            <div className="ai-button-row">
              <button
                ref={consentButtonRef}
                type="button"
                aria-disabled={isBusy || !credential.present || undefined}
                onClick={() => {
                  if (!credential.present) {
                    announceError(
                      `Add ${providerArticle} ${providerName} API key (or configure a fallback key) before turning the AI assistant on.`,
                    );
                    return;
                  }
                  handleConsentToggle(true);
                }}
              >
                {busyAction === 'consent' ? 'Enabling…' : 'Turn assistant on'}
              </button>
            </div>
          </div>
        )}
      </section>

      <section className="status-panel ai-settings-section" aria-labelledby="ai-model-heading">
        <h2 id="ai-model-heading">Default model level</h2>
        <p>
          Choose a curated level below instead of managing raw model names. Reading Room never swaps
          to another model silently if a model is unavailable or retired.
        </p>
        <p className="hint">
          Curated list version <code>{catalog.catalog_version}</code> · Prices checked{' '}
          {catalog.price_check_date}.{' '}
          {pricingUrl && (
            <a href={pricingUrl} target="_blank" rel="noopener noreferrer">
              Check current {providerInfo?.display_name || 'OpenAI'} pricing (opens in a new tab)
            </a>
          )}
        </p>

        <form className="ai-settings-form" onSubmit={handleSaveModel} noValidate>
          <fieldset className="ai-fieldset">
            <legend>Curated model level</legend>
            <div className="ai-level-options">
              {everydayModel && (
                <label className="ai-level-card" htmlFor="ai-level-everyday">
                  <input
                    id="ai-level-everyday"
                    type="radio"
                    name="default_level"
                    value="everyday"
                    checked={!useCustomModel && selectedLevel === 'everyday'}
                    onChange={() => {
                      setSelectedLevel('everyday');
                      setUseCustomModel(false);
                      markModelFormDirty();
                    }}
                  />
                  <span className="ai-level-body">
                    <span className="ai-level-title">
                      <strong>{everydayModel.label}</strong> — {everydayModel.display_name}{' '}
                      <code>{everydayModel.model_id}</code>
                    </span>
                    <span className="ai-level-desc">{everydayModel.description}</span>
                    <span className="hint">
                      ${everydayModel.input_usd_per_million} / 1M input · $
                      {everydayModel.output_usd_per_million} / 1M output · Tool support confirmed ·
                      Checked {everydayModel.price_check_date}
                    </span>
                  </span>
                </label>
              )}

              {carefulModel && (
                <label className="ai-level-card" htmlFor="ai-level-careful">
                  <input
                    id="ai-level-careful"
                    type="radio"
                    name="default_level"
                    value="careful"
                    checked={!useCustomModel && selectedLevel === 'careful'}
                    aria-describedby={carefulCostNote ? 'ai-careful-cost-note' : undefined}
                    onChange={() => {
                      setSelectedLevel('careful');
                      setUseCustomModel(false);
                      markModelFormDirty();
                    }}
                  />
                  <span className="ai-level-body">
                    <span className="ai-level-title">
                      <strong>{carefulModel.label}</strong> — {carefulModel.display_name}{' '}
                      <code>{carefulModel.model_id}</code>
                    </span>
                    <span className="ai-level-desc">{carefulModel.description}</span>
                    <span id="ai-careful-cost-note" className="hint">
                      ${carefulModel.input_usd_per_million} / 1M input · $
                      {carefulModel.output_usd_per_million} / 1M output
                      {carefulCostNote ? ` · ${carefulCostNote} compared to Everyday` : ''} · Tool
                      support confirmed · Checked {carefulModel.price_check_date}
                    </span>
                  </span>
                </label>
              )}
            </div>
          </fieldset>

          {!useCustomModel && selectedLevel === 'careful' && carefulModel && carefulCostNote && (
            <div className="notice ai-careful-cost-callout">
              <strong>Relative cost of Careful:</strong> {carefulModel.display_name} costs{' '}
              <strong>{carefulCostNote}</strong> compared to{' '}
              {everydayModel?.display_name || 'Everyday'}, derived from curated prices checked{' '}
              {carefulModel.price_check_date}.
            </div>
          )}

          <details
            className="ai-advanced-disclosure"
            open={customOpen}
            onToggle={(event) => setCustomOpen(event.currentTarget.open)}
          >
            <summary>Advanced: custom model identifier</summary>
            <div className="ai-advanced-body">
              <p className="hint">
                Optional override for power users. A custom model must support function tool calls
                and structured JSON output, and requires either entered input/output token prices or
                explicit acceptance of a conservative ${defaultHoldUsd} per-request budget hold.
              </p>

              <div className="ai-checkbox-row">
                <input
                  id="ai-use-custom-model"
                  type="checkbox"
                  checked={useCustomModel}
                  onChange={(event) => {
                    setUseCustomModel(event.target.checked);
                    markModelFormDirty();
                  }}
                />
                <label htmlFor="ai-use-custom-model">
                  Use a custom model identifier instead of the curated level
                </label>
              </div>

              {useCustomModel && (
                <div className="ai-custom-fields">
                  <div className="ai-field">
                    <label htmlFor="ai-custom-model-id">Custom model identifier</label>
                    <input
                      id="ai-custom-model-id"
                      type="text"
                      value={customModelId}
                      onChange={(event) => {
                        setCustomModelId(event.target.value);
                        markModelFormDirty();
                      }}
                      placeholder={customModelPlaceholder(providerId)}
                      autoCapitalize="none"
                      autoCorrect="off"
                      spellCheck={false}
                    />
                  </div>

                  <fieldset className="ai-fieldset">
                    <legend>Pricing for custom model</legend>
                    <div className="ai-radio-row">
                      <input
                        id="ai-custom-pricing-per-million"
                        type="radio"
                        name="custom_pricing_mode"
                        value="per_million"
                        checked={customPricingMode === 'per_million'}
                        onChange={() => {
                          setCustomPricingMode('per_million');
                          markModelFormDirty();
                        }}
                      />
                      <label htmlFor="ai-custom-pricing-per-million">
                        Enter input and output prices (USD per 1M tokens)
                      </label>
                    </div>

                    {customPricingMode === 'per_million' && (
                      <div className="ai-price-grid">
                        <div className="ai-field">
                          <label htmlFor="ai-custom-input-price">
                            Input price (USD per 1M tokens)
                          </label>
                          <input
                            id="ai-custom-input-price"
                            type="text"
                            inputMode="decimal"
                            value={customInputPrice}
                            onChange={(event) => {
                              setCustomInputPrice(event.target.value);
                              markModelFormDirty();
                            }}
                            placeholder="0.10"
                          />
                        </div>
                        <div className="ai-field">
                          <label htmlFor="ai-custom-output-price">
                            Output price (USD per 1M tokens)
                          </label>
                          <input
                            id="ai-custom-output-price"
                            type="text"
                            inputMode="decimal"
                            value={customOutputPrice}
                            onChange={(event) => {
                              setCustomOutputPrice(event.target.value);
                              markModelFormDirty();
                            }}
                            placeholder="0.50"
                          />
                        </div>
                      </div>
                    )}

                    <div className="ai-radio-row">
                      <input
                        id="ai-custom-pricing-hold"
                        type="radio"
                        name="custom_pricing_mode"
                        value="conservative_hold"
                        checked={customPricingMode === 'conservative_hold'}
                        onChange={() => {
                          setCustomPricingMode('conservative_hold');
                          markModelFormDirty();
                        }}
                      />
                      <label htmlFor="ai-custom-pricing-hold">
                        Use a conservative ${defaultHoldUsd} per-request budget hold
                      </label>
                    </div>

                    {customPricingMode === 'conservative_hold' && (
                      <div className="ai-checkbox-row ai-hold-confirm">
                        <input
                          id="ai-accept-conservative-hold"
                          type="checkbox"
                          checked={acceptConservativeHold}
                          onChange={(event) => {
                            setAcceptConservativeHold(event.target.checked);
                            markModelFormDirty();
                          }}
                        />
                        <label htmlFor="ai-accept-conservative-hold">
                          I accept a conservative ${defaultHoldUsd} per-request hold for this custom
                          model (enforced by the assistant budget ledger so unknown pricing cannot
                          bypass monthly limits).
                        </label>
                      </div>
                    )}
                  </fieldset>
                </div>
              )}
            </div>
          </details>

          <div className="ai-button-row">
            <button ref={modelSaveButtonRef} type="submit" aria-disabled={isBusy || undefined}>
              {busyAction === 'model' ? 'Saving model choice…' : 'Save model choice'}
            </button>
          </div>
        </form>
      </section>

      <section className="status-panel ai-settings-section" aria-labelledby="ai-step-cap-heading">
        <h2 id="ai-step-cap-heading">Tool-step limit per question</h2>
        <p>
          Controls how many library tool steps the assistant may take while answering one question
          before pausing and asking whether you want to continue.
        </p>
        {budget.unavailable ? (
          <p className="hint">
            Tool-step limit changes wait until the assistant budget configuration and cost ledger
            can be read again.
          </p>
        ) : (
          <form className="ai-settings-form" onSubmit={handleSaveStepCap} noValidate>
            <div className="ai-field ai-step-cap-field">
              <label htmlFor="ai-tool-step-cap">Maximum tool steps per question (1–20)</label>
              <input
                id="ai-tool-step-cap"
                name="tool_step_cap"
                type="text"
                inputMode="numeric"
                value={stepCapInput}
                onChange={(event) => {
                  setStepCapInput(event.target.value);
                  markStepCapDirty();
                }}
                aria-describedby="ai-tool-step-cap-help"
              />
              <p id="ai-tool-step-cap-help" className="hint">
                Default is 8 steps. Keeping a moderate limit prevents runaway tool loops and
                surprises in your monthly budget.
              </p>
            </div>
            <div className="ai-button-row">
              <button type="submit" className="secondary" aria-disabled={isBusy || undefined}>
                {busyAction === 'step_cap' ? 'Saving step limit…' : 'Save tool-step limit'}
              </button>
            </div>
          </form>
        )}
      </section>

      <section className="status-panel ai-settings-section" aria-labelledby="ai-test-heading">
        <h2 id="ai-test-heading">Test connection</h2>
        <p>
          Checks your active {providerInfo?.display_name || 'OpenAI'} key and verifies that{' '}
          <code>{activeModel.model_id}</code> is available using a non-billable model listing check.
          No library text is sent and nothing is charged.
        </p>
        <div className="ai-button-row">
          <button type="button" aria-disabled={isBusy || undefined} onClick={handleTestConnection}>
            {busyAction === 'test' ? 'Testing connection…' : 'Test connection'}
          </button>
        </div>

        {testResult && (
          <div
            className={`notice ai-test-result${testResult.ok ? ' ai-test-result-ok' : ' review-error'}`}
            aria-label="Connection test result"
          >
            <h3>{outcomeHeading(testResult.outcome)}</h3>
            <p>{testResult.message}</p>
            <p className="hint">
              Checked model <code>{testResult.model}</code> · Non-billable check ·{' '}
              {formatIsoTimestamp(testResult.checked_at)}
            </p>
            {testResult.outcome === 'model_unavailable' &&
              testResult.suggested_level &&
              testResult.suggested_model_label && (
                <div className="ai-button-row">
                  <button
                    type="button"
                    className="secondary"
                    aria-disabled={isBusy || undefined}
                    onClick={() =>
                      handleSwitchToSuggestedLevel(testResult.suggested_level ?? 'everyday')
                    }
                  >
                    Switch to {testResult.suggested_model_label}
                  </button>
                </div>
              )}
          </div>
        )}
      </section>
    </div>
  );
}
