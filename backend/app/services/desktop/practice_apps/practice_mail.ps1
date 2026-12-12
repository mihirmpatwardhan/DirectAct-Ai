<#
DirectAct Practice Mail — a local, offline practice e-mail application.

Used by the automated desktop tests and the safe demonstration. It never connects to the network:
"Send" only writes the message (recipient, subject, body, attachment names) as JSON into the outbox
folder given on the command line, and shows "Message sent" in the window. Controls are standard
WinForms controls, so they are exposed through Windows UI Automation exactly like a real application.

  powershell -NoProfile -ExecutionPolicy Bypass -STA -File practice_mail.ps1 -Outbox <folder>
#>
param([string]$Outbox = "$env:TEMP\directact-practice-mail")
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()
New-Item -ItemType Directory -Force -Path $Outbox | Out-Null

function New-Label($text, $x, $y) {
    $l = New-Object System.Windows.Forms.Label
    $l.Text = $text; $l.Location = New-Object System.Drawing.Point($x, $y); $l.AutoSize = $true
    return $l
}

$main = New-Object System.Windows.Forms.Form
$main.Text = 'Practice Mail - Inbox'
$main.Size = New-Object System.Drawing.Size(520, 360)
$main.StartPosition = 'CenterScreen'

$newBtn = New-Object System.Windows.Forms.Button
$newBtn.Text = 'New message'; $newBtn.AccessibleName = 'New message'
$newBtn.Location = New-Object System.Drawing.Point(12, 12); $newBtn.Size = New-Object System.Drawing.Size(130, 30)
$main.Controls.Add($newBtn)

$main.Controls.Add((New-Label 'Sent items' 12 56))
$sent = New-Object System.Windows.Forms.ListBox
$sent.AccessibleName = 'Sent items'
$sent.Location = New-Object System.Drawing.Point(12, 76); $sent.Size = New-Object System.Drawing.Size(480, 180)
$main.Controls.Add($sent)

$status = New-Object System.Windows.Forms.Label
$status.Text = 'Ready'
$status.Location = New-Object System.Drawing.Point(12, 270); $status.Size = New-Object System.Drawing.Size(480, 24)
$main.Controls.Add($status)

$script:composeOpen = $false

$newBtn.Add_Click({
    if ($script:composeOpen) { return }
    $script:composeOpen = $true
    $script:f = New-Object System.Windows.Forms.Form
    $script:f.Text = 'New message - Practice Mail'
    $script:f.Size = New-Object System.Drawing.Size(560, 470)
    $script:f.StartPosition = 'CenterScreen'

    $script:f.Controls.Add((New-Label 'To' 12 16))
    $script:to = New-Object System.Windows.Forms.TextBox
    $script:to.AccessibleName = 'To'; $script:to.Location = New-Object System.Drawing.Point(90, 12); $script:to.Size = New-Object System.Drawing.Size(440, 24)
    $script:f.Controls.Add($script:to)

    $script:f.Controls.Add((New-Label 'Subject' 12 48))
    $script:subj = New-Object System.Windows.Forms.TextBox
    $script:subj.AccessibleName = 'Subject'; $script:subj.Location = New-Object System.Drawing.Point(90, 44); $script:subj.Size = New-Object System.Drawing.Size(440, 24)
    $script:f.Controls.Add($script:subj)

    $script:f.Controls.Add((New-Label 'Message' 12 80))
    $script:body = New-Object System.Windows.Forms.TextBox
    $script:body.AccessibleName = 'Message body'; $script:body.Multiline = $true; $script:body.ScrollBars = 'Vertical'
    $script:body.Location = New-Object System.Drawing.Point(90, 78); $script:body.Size = New-Object System.Drawing.Size(440, 180)
    $script:f.Controls.Add($script:body)

    $script:attachBtn = New-Object System.Windows.Forms.Button
    $script:attachBtn.Text = 'Attach file'; $script:attachBtn.AccessibleName = 'Attach file'
    $script:attachBtn.Location = New-Object System.Drawing.Point(90, 268); $script:attachBtn.Size = New-Object System.Drawing.Size(110, 28)
    $script:f.Controls.Add($script:attachBtn)

    $script:f.Controls.Add((New-Label 'Attachments' 12 306))
    $script:atts = New-Object System.Windows.Forms.ListBox
    $script:atts.AccessibleName = 'Attachments'
    $script:atts.Location = New-Object System.Drawing.Point(90, 304); $script:atts.Size = New-Object System.Drawing.Size(440, 60)
    $script:f.Controls.Add($script:atts)

    $script:sendBtn = New-Object System.Windows.Forms.Button
    $script:sendBtn.Text = 'Send'; $script:sendBtn.AccessibleName = 'Send'
    $script:sendBtn.Location = New-Object System.Drawing.Point(420, 380); $script:sendBtn.Size = New-Object System.Drawing.Size(110, 30)
    $script:f.Controls.Add($script:sendBtn)

    $script:draftBtn = New-Object System.Windows.Forms.Button
    $script:draftBtn.Text = 'Save draft'; $script:draftBtn.AccessibleName = 'Save draft'
    $script:draftBtn.Location = New-Object System.Drawing.Point(300, 380); $script:draftBtn.Size = New-Object System.Drawing.Size(110, 30)
    $script:f.Controls.Add($script:draftBtn)

    $script:cstatus = New-Object System.Windows.Forms.Label
    $script:cstatus.Text = ''
    $script:cstatus.Location = New-Object System.Drawing.Point(12, 386); $script:cstatus.Size = New-Object System.Drawing.Size(280, 24)
    $script:f.Controls.Add($script:cstatus)

    $script:paths = New-Object System.Collections.ArrayList

    $script:attachBtn.Add_Click({
        $dlg = New-Object System.Windows.Forms.OpenFileDialog
        $dlg.Title = 'Attach file'
        $dlg.Filter = 'All files (*.*)|*.*'
        if ($dlg.ShowDialog($script:f) -eq [System.Windows.Forms.DialogResult]::OK) {
            # Simulated upload delay, like a real client that attaches asynchronously.
            $script:cstatus.Text = 'Attaching...'
            $script:f.Refresh()
            Start-Sleep -Milliseconds 400
            $fi = Get-Item -LiteralPath $dlg.FileName
            [void]$script:paths.Add($fi.FullName)
            $kb = [math]::Ceiling($fi.Length / 1024)
            [void]$script:atts.Items.Add("$($fi.Name) ($kb KB)")
            $script:cstatus.Text = "Attached $($fi.Name)"
        }
    })

    $script:save = {
        param($kind)
        $msg = [ordered]@{
            kind = $kind; to = $script:to.Text; subject = $script:subj.Text; body = $script:body.Text
            attachments = @($script:paths | ForEach-Object { Split-Path $_ -Leaf })
            attachment_paths = @($script:paths)
            at = (Get-Date).ToString('o')
        }
        $name = "$kind-" + (Get-Date).ToString('yyyyMMdd-HHmmss-fff') + '.json'
        ($msg | ConvertTo-Json -Depth 4) | Set-Content -LiteralPath (Join-Path $Outbox $name) -Encoding UTF8
    }

    $script:sendBtn.Add_Click({
        if (-not $script:to.Text.Trim()) { $script:cstatus.Text = 'Add a recipient first'; return }
        & $script:save 'sent'
        [void]$sent.Items.Add("To $($script:to.Text): $($script:subj.Text)")
        $status.Text = "Message sent to $($script:to.Text)"
        $script:f.Close()
    })
    $script:draftBtn.Add_Click({ & $script:save 'draft'; $script:cstatus.Text = 'Draft saved' })
    $script:f.Add_FormClosed({ $script:composeOpen = $false })
    $script:f.Show($main)
})

[System.Windows.Forms.Application]::Run($main)
