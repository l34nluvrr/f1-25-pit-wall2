# Speech-to-text worker for the F1 race engineer (Windows only).
#
# Uses the speech recognition that is built into Windows (System.Speech), so no
# pip packages are needed. Python starts this script and talks to it with lines
# on standard input / standard output:
#
#   Python -> worker:   START   begin listening to the default microphone
#                       STOP    stop listening and reply with what was heard
#                       QUIT    exit
#   worker -> Python:   READY <culture>   recognizer is loaded
#                       RESULT <text>     reply to STOP (text may be empty)
#                       ERROR <message>
#
# The C# below is kept to C# 5 syntax so Windows PowerShell 5.1 can compile it.
param([string]$Culture = 'en-US')

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

Add-Type -AssemblyName System.Speech

$code = @'
using System;
using System.Speech.Recognition;
using System.Text;
using System.Threading;

public static class F1Worker
{
    static SpeechRecognitionEngine engine;
    static StringBuilder heard = new StringBuilder();
    static object gate = new object();
    static ManualResetEvent completed = new ManualResetEvent(true);
    static bool listening = false;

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

    static void OnRecognized(object sender, SpeechRecognizedEventArgs e)
    {
        lock (gate)
        {
            if (heard.Length > 0) heard.Append(' ');
            heard.Append(e.Result.Text);
        }
    }

    static void OnCompleted(object sender, RecognizeCompletedEventArgs e)
    {
        if (e.Error != null) Say("ERROR " + Flat(e.Error.Message));
        completed.Set();
    }

    static void Start()
    {
        if (listening) return;
        lock (gate) { heard.Length = 0; }
        completed.Reset();
        engine.RecognizeAsync(RecognizeMode.Multiple);
        listening = true;
    }

    static void Stop()
    {
        if (!listening) { Say("RESULT "); return; }
        engine.RecognizeAsyncStop();
        completed.WaitOne(3000);
        listening = false;
        string text;
        lock (gate) { text = heard.ToString().Trim(); }
        Say("RESULT " + Flat(text));
    }

    public static void Run(string wantedCulture)
    {
        try
        {
            RecognizerInfo chosen = null;
            foreach (RecognizerInfo info in SpeechRecognitionEngine.InstalledRecognizers())
            {
                if (chosen == null) chosen = info;
                if (info.Culture.Name.Equals(wantedCulture, StringComparison.OrdinalIgnoreCase))
                {
                    chosen = info;
                    break;
                }
            }
            if (chosen == null)
            {
                Say("ERROR No Windows speech recognizer is installed (Settings > Time and language > Speech).");
                return;
            }
            engine = new SpeechRecognitionEngine(chosen);
            engine.LoadGrammar(new DictationGrammar());
            engine.SetInputToDefaultAudioDevice();
            engine.SpeechRecognized += OnRecognized;
            engine.RecognizeCompleted += OnCompleted;
            Say("READY " + chosen.Culture.Name);
        }
        catch (Exception ex)
        {
            Say("ERROR " + Flat(ex.Message));
            return;
        }

        string line;
        while ((line = Console.In.ReadLine()) != null)
        {
            line = line.Trim();
            try
            {
                if (line == "START") Start();
                else if (line == "STOP") Stop();
                else if (line == "QUIT") break;
            }
            catch (Exception ex)
            {
                listening = false;
                Say("ERROR " + Flat(ex.Message));
            }
        }
    }
}
'@

Add-Type -ReferencedAssemblies 'System.Speech' -TypeDefinition $code -Language CSharp
[F1Worker]::Run($Culture)
