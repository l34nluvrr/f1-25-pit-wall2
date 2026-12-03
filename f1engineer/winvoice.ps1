# Text-to-speech worker for the F1 race engineer (Windows only).
#
# Uses the voices that are built into Windows (System.Speech.Synthesis), so no pip
# packages are needed. Python starts this script and talks to it with lines:
#
#   Python -> worker:   SPEAK <text>   say this (one at a time)
#                       CANCEL         stop talking now
#                       VOICES         list installed voices
#                       QUIT           exit
#   worker -> Python:   READY <voice name>
#                       DONE           finished the last SPEAK
#                       CANCELLED      the last SPEAK was cut off
#                       VOICE <name>   (one per installed voice) then VOICES_END
#                       ERROR <message>
#
# The C# below is kept to C# 5 syntax so Windows PowerShell 5.1 can compile it.
param([string]$Voice = '', [int]$Rate = 0, [int]$Volume = 100)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

Add-Type -AssemblyName System.Speech

$code = @'
using System;
using System.Speech.Synthesis;

public static class F1Voice
{
    static SpeechSynthesizer synth;

    static void Say(string s)
    {
        Console.Out.WriteLine(s);
        Console.Out.Flush();
    }

    static string Flat(string s)
    {
        if (s == null) return "";
        return s.Replace("\r", " ").Replace("\n", " ");
    }

    static void OnCompleted(object sender, SpeakCompletedEventArgs e)
    {
        if (e.Error != null) Say("ERROR " + Flat(e.Error.Message));
        else if (e.Cancelled) Say("CANCELLED");
        else Say("DONE");
    }

    public static void Run(string wantedVoice, int rate, int volume)
    {
        try
        {
            synth = new SpeechSynthesizer();
            synth.SetOutputToDefaultAudioDevice();
            if (wantedVoice != null && wantedVoice.Length > 0)
            {
                try { synth.SelectVoice(wantedVoice); }
                catch (Exception) { Say("ERROR Voice not found: " + wantedVoice + " (using the default voice)"); }
            }
            synth.Rate = Math.Max(-10, Math.Min(10, rate));
            synth.Volume = Math.Max(0, Math.Min(100, volume));
            synth.SpeakCompleted += OnCompleted;
            Say("READY " + synth.Voice.Name);
        }
        catch (Exception ex)
        {
            Say("ERROR " + Flat(ex.Message));
            return;
        }

        string line;
        while ((line = Console.In.ReadLine()) != null)
        {
            try
            {
                if (line.StartsWith("SPEAK "))
                {
                    synth.SpeakAsync(line.Substring(6));
                }
                else if (line.Trim() == "CANCEL")
                {
                    synth.SpeakAsyncCancelAll();
                }
                else if (line.Trim() == "VOICES")
                {
                    foreach (InstalledVoice v in synth.GetInstalledVoices())
                    {
                        if (v.Enabled) Say("VOICE " + v.VoiceInfo.Name);
                    }
                    Say("VOICES_END");
                }
                else if (line.Trim() == "QUIT")
                {
                    break;
                }
            }
            catch (Exception ex)
            {
                Say("ERROR " + Flat(ex.Message));
            }
        }
        try { synth.SpeakAsyncCancelAll(); } catch (Exception) { }
    }
}
'@

Add-Type -ReferencedAssemblies 'System.Speech' -TypeDefinition $code -Language CSharp
[F1Voice]::Run($Voice, $Rate, $Volume)
