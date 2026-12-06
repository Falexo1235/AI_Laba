// BepInEx 5 Unity Mono documentation:
// https://docs.bepinex.dev/articles/dev_guide/plugin_tutorial/2_plugin_start.html
using BepInEx;

[BepInPlugin("local.komoder.example", "Komoder Example", "1.0.0")]
public sealed class ExamplePlugin : BaseUnityPlugin
{
    private void Awake()
    {
        Logger.LogInfo("Komoder Example loaded");
    }
}
