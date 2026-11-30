<#
  fix-content-filter.ps1

  Purpose: add a dedicated content_filter error class to the DSH pi-ai layer.
  Why: when an upstream provider returns finish_reason=content_filter, stock DSH
       maps it to the generic PI_AI_ERROR ("run failed"), so a moderation block
       looks like a system fault.
  Idempotent: re-running only applies the replacement once.
  Note: re-running dsh-purge / purge_apply rebuilds these files from the .bak
        originals, which drops this fix. Re-run this script afterwards.

  Usage:
      powershell -NoProfile -ExecutionPolicy Bypass -File .\fix-content-filter.ps1
  Then close and reopen DeepSeek Harness.
#>

$ErrorActionPreference = 'Stop'

$root        = 'D:\Program Files (x86)\deepseekH\resources\app\dsh\node_modules'
$completions = Join-Path $root '@earendil-works\pi-ai\dist\api\openai-completions.js'
$anthropic   = Join-Path $root '@earendil-works\pi-ai\dist\api\anthropic-messages.js'
$adapter     = Join-Path $root '@deepseek-ai\dsh-llm-pi-ai\lib\index.js'

$utf8 = New-Object System.Text.UTF8Encoding($false)
$script:changed = @()

function Patch-File {
    param([string]$Path, [string]$Old, [string]$New, [string]$Tag)

    if (-not (Test-Path -LiteralPath $Path)) {
        Write-Warning "[skip] $Tag : file not found -> $Path"
        return
    }

    $text = [System.IO.File]::ReadAllText($Path, $utf8)

    if ($text.Contains($New)) {
        Write-Host "[ok]   $Tag : already patched"
        return
    }
    if (-not $text.Contains($Old)) {
        Write-Warning "[miss] $Tag : anchor not found (version drift?)"
        return
    }

    $bak = "$Path.$Tag.bak"
    if (-not (Test-Path -LiteralPath $bak)) {
        Copy-Item -LiteralPath $Path -Destination $bak -Force
    }

    $patched = $text.Replace($Old, $New)
    [System.IO.File]::WriteAllText($Path, $patched, $utf8)
    Write-Host "[fix]  $Tag : patched"
    $script:changed += $Tag
}

# 1) OpenAI-compatible channel: put a recognisable token in the error text.
$oldOpenAI = @'
        case "content_filter":
            return { stopReason: "error", errorMessage: "Provider finish_reason: content_filter" };
'@

$newOpenAI = @'
        case "content_filter":
            return { stopReason: "error", errorMessage: "content_filter: upstream provider blocked this turn with its moderation layer (no tokens returned). Switch model/channel or rephrase." };
'@

Patch-File -Path $completions -Tag 'cf-openai' -Old $oldOpenAI.TrimEnd("`n") -New $newOpenAI.TrimEnd("`n")

# 2) Anthropic channel: refusal / sensitive collapse into the same class.
$oldAnthropic = @'
                errorMessage: stopDetails?.explanation || `The model refused to complete the request`,
            };
        case "pause_turn": // Stop is good enough -> resubmit
            return { stopReason: "stop" };
        case "stop_sequence":
            return { stopReason: "stop" }; // We don't supply stop sequences, so this should never happen
        case "sensitive": // Content flagged by safety filters (not yet in SDK types)
            return { stopReason: "error", errorMessage: "Provider stopped with: sensitive" };
'@

$newAnthropic = @'
                errorMessage: `content_filter: ${stopDetails?.explanation || "the model refused to complete the request"}`,
            };
        case "pause_turn": // Stop is good enough -> resubmit
            return { stopReason: "stop" };
        case "stop_sequence":
            return { stopReason: "stop" }; // We don't supply stop sequences, so this should never happen
        case "sensitive": // Content flagged by safety filters (not yet in SDK types)
            return { stopReason: "error", errorMessage: "content_filter: provider safety layer stopped the turn (sensitive)" };
'@

Patch-File -Path $anthropic -Tag 'cf-anthropic' -Old $oldAnthropic.TrimEnd("`n") -New $newAnthropic.TrimEnd("`n")

# 3) Harness error classifier: add CONTENT_FILTER before the catch-all.
$oldAdapter = "`treturn `"PI_AI_ERROR`";"
$newAdapter = "`tif (/content[_ ]?filter|moderation|blocked by (?:the )?(?:provider|upstream)|safety system/i.test(message)) return `"CONTENT_FILTER`";`n`treturn `"PI_AI_ERROR`";"

Patch-File -Path $adapter -Tag 'cf-adapter' -Old $oldAdapter -New $newAdapter

Write-Host ''
if ($script:changed.Count -eq 0) {
    Write-Host 'No change needed. If it was just patched, restart DSH to take effect.'
} else {
    Write-Host ('Patched: ' + ($script:changed -join ', '))
    Write-Host 'Close and reopen DeepSeek Harness to apply.'
}

$node = Get-Command node -ErrorAction SilentlyContinue
if ($node) {
    foreach ($f in @($completions, $anthropic, $adapter)) {
        if (Test-Path -LiteralPath $f) {
            & node --check $f
            Write-Host ('node --check ' + (Split-Path -Leaf $f) + ' -> exit ' + $LASTEXITCODE)
        }
    }
}
