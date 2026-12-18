using System;
using System.Collections;
using System.Collections.Generic;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using BepInEx;
using HarmonyLib;
using UnityEngine;
using UnityEngine.Networking;

[BepInPlugin("com.mtoollocal.bridge", "MToolLocal Bridge", "0.1.0")]
public class TranslationBridge : BaseUnityPlugin
{
    private static TranslationBridge instance;
    private static readonly HashSet<Component> changing = new HashSet<Component>();
    private static readonly Dictionary<int, string> lastSource = new Dictionary<int, string>();
    private static readonly Dictionary<string, string> applied = new Dictionary<string, string>();
    private static readonly HashSet<string> pending = new HashSet<string>();
    private static readonly Dictionary<string, List<Component>> watchers = new Dictionary<string, List<Component>>();

    private void Awake()
    {
        instance = this;
        string endpoint = Config.Bind("General", "Endpoint", "http://127.0.0.1:8765",
            "MToolLocal backend address").Value;
        Endpoint = endpoint.TrimEnd('/');
        FontFamily = Config.Bind("General", "FontFamily", "",
            "Optional OS font family for CJK text, e.g. Microsoft YaHei. Leave empty to keep game font.").Value ?? "";

        var harmony = new Harmony("com.mtoollocal.bridge");
        var textSetter = AccessTools.Method(typeof(UnityEngine.UI.Text), "set_text", new Type[] { typeof(string) });
        if (textSetter != null)
            harmony.Patch(textSetter, postfix: new HarmonyMethod(typeof(TranslationBridge)
                .GetMethod("TextPostfix", BindingFlags.Static | BindingFlags.NonPublic)));

        var tmpType = AccessTools.TypeByName("TMPro.TMP_Text");
        if (tmpType != null)
        {
            var tmpSetter = AccessTools.Method(tmpType, "set_text", new Type[] { typeof(string) });
            var postfix = typeof(TranslationBridge).GetMethod("TmpPostfix",
                BindingFlags.Static | BindingFlags.NonPublic);
            if (tmpSetter != null && postfix != null)
                harmony.Patch(tmpSetter, postfix: new HarmonyMethod(postfix));
            Logger.LogInfo("TMP_Text hook installed");
        }

        StartCoroutine(PollLoop());
        Logger.LogInfo("MToolLocal bridge loaded. Endpoint=" + Endpoint);
    }

    public static string Endpoint = "http://127.0.0.1:8765";
    private static string FontFamily = "";

    private static string Hash(string text)
    {
        using (var sha = SHA256.Create())
        {
            byte[] bytes = sha.ComputeHash(Encoding.UTF8.GetBytes(text));
            var sb = new StringBuilder();
            for (int i = 0; i < 16; i++) sb.Append(bytes[i].ToString("x2"));
            return sb.ToString();
        }
    }

    private static string EscapeJson(string s)
    {
        var sb = new StringBuilder();
        foreach (char c in s)
        {
            if (c == '"' || c == '\\') sb.Append('\\');
            if (c == '\n') sb.Append("\\n");
            else if (c == '\r') sb.Append("\\r");
            else if (c == '\t') sb.Append("\\t");
            else sb.Append(c);
        }
        return sb.ToString();
    }

    private static void TextPostfix(UnityEngine.UI.Text __instance)
    {
        Hook(__instance, __instance.text);
    }

    private static void TmpPostfix(object __instance)
    {
        var prop = __instance.GetType().GetProperty("text", BindingFlags.Public | BindingFlags.Instance);
        string text = prop != null ? prop.GetValue(__instance, null) as string : "";
        Hook(__instance as Component, text);
    }

    private static void Hook(Component component, string text)
    {
        if (component == null || string.IsNullOrEmpty(text) || text.Length < 2) return;
        if (changing.Contains(component)) return;

        int id = component.GetInstanceID();
        string key = Hash(text);
        if (lastSource.ContainsKey(id) && lastSource[id] == key) return;
        lastSource[id] = key;

        if (!watchers.ContainsKey(key)) watchers[key] = new List<Component>();
        if (!watchers[key].Contains(component)) watchers[key].Add(component);

        if (applied.ContainsKey(key))
        {
            Apply(component, applied[key]);
            return;
        }
        if (pending.Contains(key)) return;
        pending.Add(key);
        if (instance != null) instance.StartCoroutine(SendCapture(text, key));
    }

    private static void ApplyFont(Component component)
    {
        if (string.IsNullOrEmpty(FontFamily)) return;
        try
        {
            var ugui = component as UnityEngine.UI.Text;
            if (ugui != null)
            {
                ugui.font = Font.CreateDynamicFontFromOSFont(FontFamily, ugui.fontSize);
                return;
            }
            var tmpType = AccessTools.TypeByName("TMPro.TMP_Text");
            if (tmpType == null || !tmpType.IsInstanceOfType(component)) return;
            var fontAssetType = AccessTools.TypeByName("TMPro.TMP_FontAsset");
            if (fontAssetType == null) return;
            var create = AccessTools.Method(fontAssetType, "CreateFontAsset", new[] { typeof(Font) });
            if (create == null) return;
            var osFont = Font.CreateDynamicFontFromOSFont(FontFamily, 32);
            var asset = create.Invoke(null, new object[] { osFont });
            var prop = component.GetType().GetProperty("font",
                BindingFlags.Public | BindingFlags.Instance);
            if (prop != null && prop.CanWrite) prop.SetValue(component, asset, null);
        }
        catch (Exception e)
        {
            Debug.LogWarning("[MToolLocal] font override failed: " + e.Message);
        }
    }

    private static void Apply(Component component, string translation)
    {
        if (component == null || string.IsNullOrEmpty(translation)) return;
        changing.Add(component);
        try
        {
            ApplyFont(component);
            var text = component as UnityEngine.UI.Text;
            if (text != null) text.text = translation;
            else
            {
                var prop = component.GetType().GetProperty("text", BindingFlags.Public | BindingFlags.Instance);
                if (prop != null && prop.CanWrite) prop.SetValue(component, translation, null);
            }
        }
        finally
        {
            changing.Remove(component);
        }
    }

    private static IEnumerator SendCapture(string text, string key)
    {
        string url = Endpoint + "/api/unity/capture";
        string json = "{\"text\":\"" + EscapeJson(text) + "\",\"context\":\"unity\"}";
        byte[] body = Encoding.UTF8.GetBytes(json);
        var req = new UnityWebRequest(url, "POST");
        req.uploadHandler = new UploadHandlerRaw(body);
        req.downloadHandler = new DownloadHandlerBuffer();
        req.SetRequestHeader("Content-Type", "application/json");
        yield return req.SendWebRequest();
        req.Dispose();
    }

    [Serializable]
    private class ResultDto
    {
        public string status;
        public string text;
        public string error;
    }

    private static IEnumerator PollLoop()
    {
        while (true)
        {
            yield return new WaitForSeconds(0.3f);
            var keys = new List<string>(pending);
            foreach (string key in keys)
            {
                var req = UnityWebRequest.Get(Endpoint + "/api/unity/result?key=" + key);
                yield return req.SendWebRequest();
                bool ok = !req.isNetworkError && !req.isHttpError;
                ResultDto dto = null;
                if (ok)
                {
                    try { dto = JsonUtility.FromJson<ResultDto>(req.downloadHandler.text); }
                    catch { }
                }
                req.Dispose();
                if (dto == null) continue;
                if (dto.status == "done")
                {
                    applied[key] = dto.text;
                    pending.Remove(key);
                    if (watchers.ContainsKey(key))
                        foreach (var c in watchers[key]) Apply(c, dto.text);
                }
                else if (dto.status == "error")
                {
                    Debug.LogWarning("[MToolLocal] translate failed: " + key + " " + dto.error);
                    pending.Remove(key);
                }
            }
        }
    }
}
