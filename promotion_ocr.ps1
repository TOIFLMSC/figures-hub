param([Parameter(Mandatory=$true)][string]$InputFile)
$ErrorActionPreference='Stop'
$marker = Join-Path $HOME '.ml-hub\figures.json'
if (Test-Path -LiteralPath $marker) {
    $link = Get-Content -Raw -LiteralPath $marker -Encoding UTF8 | ConvertFrom-Json
    if ($PSScriptRoot.StartsWith(($link.workspace + '\'), [StringComparison]::OrdinalIgnoreCase)) {
        if ($env:MLHUB_OCR_ATTEMPT -notmatch '^[a-f0-9]{24}$') { throw 'Start through promotion_ocr.py' }
        $key = [IO.File]::ReadAllText((Join-Path $link.home 'keys\figures.project')).Trim()
        $endpoint = "http://127.0.0.1:18767/v1/attempts/$env:MLHUB_OCR_ATTEMPT/report"
        $body = @{phase='heartbeat'; child_pid=$PID} | ConvertTo-Json
        $reply = Invoke-RestMethod -Uri $endpoint -Method Post -Headers @{Authorization="Bearer $key"} -ContentType 'application/json' -Body $body -MaximumRedirection 0
        if ($reply.stop) { throw 'ML Hub paused' }
    }
}
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Await-WinRT($Operation, [Type]$ResultType) {
    $task=$asTask.MakeGenericMethod($ResultType).Invoke($null,@($Operation))
    $task.GetAwaiter().GetResult()
}
$language=New-Object Windows.Globalization.Language('ru')
$engine=[Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language)
if (!$engine) { throw 'Russian OCR engine is unavailable' }
foreach ($path in Get-Content -LiteralPath $InputFile -Encoding UTF8) {
    $stream=$null; $file=$null; $bitmap=$null
    try {
        $file=[IO.File]::OpenRead($path)
        $stream=[System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($file)
        $decoder=Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $width=[double]$decoder.PixelWidth; $height=[double]$decoder.PixelHeight
        $scale=[Math]::Min(1,1200/[Math]::Max($width,$height))
        $transform=New-Object Windows.Graphics.Imaging.BitmapTransform
        $transform.ScaledWidth=[Math]::Max(1,[int]($width*$scale))
        $transform.ScaledHeight=[Math]::Max(1,[int]($height*$scale))
        $bitmap=Await-WinRT ($decoder.GetSoftwareBitmapAsync([Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
            [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied,$transform,
            [Windows.Graphics.Imaging.ExifOrientationMode]::IgnoreExifOrientation,
            [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage)) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $result=Await-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $lines=@(foreach($line in $result.Lines) {
            if (!$line.Words.Count) { continue }
            $left=1.0; $top=1.0; $right=0.0; $bottom=0.0; $area=0.0
            foreach($word in $line.Words) {
                $r=$word.BoundingRect; $w=$bitmap.PixelWidth; $h=$bitmap.PixelHeight
                $left=[Math]::Min($left,$r.X/$w); $top=[Math]::Min($top,$r.Y/$h)
                $right=[Math]::Max($right,($r.X+$r.Width)/$w); $bottom=[Math]::Max($bottom,($r.Y+$r.Height)/$h)
                $area+=($r.Width/$w)*($r.Height/$h)
            }
            @{text=$line.Text; width=$right-$left; height=$bottom-$top; area=$area}
        })
        @{name=[IO.Path]::GetFileName($path); lines=$lines} | ConvertTo-Json -Compress -Depth 5
    } catch {
        @{name=[IO.Path]::GetFileName($path); error=$_.Exception.Message} | ConvertTo-Json -Compress
    } finally {
        if ($bitmap) { $bitmap.Dispose() }; if ($stream) { $stream.Dispose() }; if ($file) { $file.Dispose() }
    }
}
