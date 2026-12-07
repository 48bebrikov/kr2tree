param(
    [Parameter(Mandatory)][string] $ProgramPath,
    [Parameter(Mandatory)][string] $OutputPath
)
$ErrorActionPreference = 'Stop'
$programFile = (Resolve-Path -LiteralPath $ProgramPath).Path
$extract = @'
import sys
from rdflib import Graph, URIRef
from urllib.parse import urlsplit

hosts = {"snomed.info", "qudt.org", "ichd-3.org", "icd.who.int", "cr.minzdrav.gov.ru"}
graph = Graph().parse(sys.argv[1], format="turtle")
terms = {str(term) for row in graph for term in row
         if isinstance(term, URIRef) and urlsplit(str(term)).netloc in hosts}
print("\n".join(sorted(terms)))
'@
$uris = & python -B -c $extract $programFile
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$ichdIndex = 'https://ichd-3.org/8-headache-attributed-to-a-substance-or-its-withdrawal/8-2-medication-overuse-headache-moh/'
$ichdLinks = @{}
foreach ($indexUrl in @($ichdIndex, ($ichdIndex + '8-2-3-simple-analgesic-overuse-headache/'))) {
    try {
        $index = Invoke-WebRequest -Uri $indexUrl -Headers @{Accept='text/html'} -TimeoutSec 10 -ErrorAction Stop
        foreach ($link in $index.Links) {
            if ($link.href -like "$ichdIndex*") {
                $ichdLinks[$link.href] = @($indexUrl, [net.webutility]::HtmlDecode(($link.outerHTML -replace '<[^>]+>', '')).Trim())
            }
        }
    } catch { Write-Verbose "ICHD index unavailable: $indexUrl" }
}
$results = $uris | ForEach-Object -Parallel {
    $uri = $_
    try {
        if ($uri -match '^http://snomed.info/id/([0-9]+)$') {
            $code = $Matches[1]
            $lookup = 'https://tx.fhir.org/r4/CodeSystem/$lookup?system=http%3A%2F%2Fsnomed.info%2Fsct&property=inactive&code=' + $code
            $data = (Invoke-RestMethod -Uri $lookup -TimeoutSec 8 -ErrorAction Stop).parameter
            $status = ($data | Where-Object name -eq 'property').part | Where-Object name -eq 'value'
            [pscustomobject]@{
                uri=$uri; source=$lookup; verified=($status.valueBoolean -eq $false)
                version=($data | Where-Object name -eq 'version').valueString
                display=($data | Where-Object name -eq 'display').valueString
            }
        } else {
            $lookup = $uri -replace '^http:', 'https:'
            $page = Invoke-WebRequest -Uri $lookup -Headers @{Accept='text/html'} -TimeoutSec 10 -MaximumRedirection 5 -SkipHttpErrorCheck -ErrorAction Stop
            $resolved = $page.BaseResponse.RequestMessage.RequestUri.AbsoluteUri
            $body = if ($page.Content -is [byte[]]) { [Text.Encoding]::UTF8.GetString($page.Content) } else { [string]$page.Content }
            $title = [regex]::Match($body, '(?is)<title[^>]*>(.*?)</title>').Groups[1].Value.Trim()
            $ok = $page.StatusCode -eq 200
            $verification = 'direct'
            $source = $lookup
            if (([uri]$uri).Host -eq 'ichd-3.org') {
                $major = [regex]::Match(([uri]$uri).Segments[-1], '^(\d+(?:-\d+)+)').Value.Replace('-', '.')
                $codePattern = '^\s*' + [regex]::Escape($major) + '(?!\d|\.)'
                $ok = $ok -and $major -and ($title -match $codePattern)
                $officialLinks = $using:ichdLinks
                $official = $officialLinks[$uri]
                if (-not $ok -and $official -and $official[1] -match $codePattern) {
                    $source = $official[0]
                    $title = $official[1]
                    $verification = 'officialIndex'
                    $ok = $true
                }
            } elseif (([uri]$uri).Host -eq 'qudt.org') {
                $ok = $ok -and $body.Contains($uri)
            } elseif (([uri]$uri).Host -eq 'icd.who.int') {
                $verification = 'browserAvailable'
            }
            [pscustomobject]@{uri=$uri; source=$source; verified=[bool]$ok; verification=$verification; httpStatus=$page.StatusCode; resolved=$resolved; title=$title}
        }
    } catch { [pscustomobject]@{uri=$uri; verified=$false; error=$_.Exception.Message} }
} -ThrottleLimit 4
$results | Sort-Object uri | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $OutputPath -Encoding utf8
$results | Group-Object verified | Select-Object Name,Count
