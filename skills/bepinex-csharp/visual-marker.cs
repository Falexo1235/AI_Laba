using BepInEx;
using UnityEngine;

[BepInPlugin("local.komoder.marker-example", "Visual Marker Example", "1.0.0")]
public sealed class VisualMarkerExample : BaseUnityPlugin
{
    private GameObject marker;
    private Transform target;

    private void LateUpdate()
    {
        Transform current = ResolveTarget();
        if (current == null)
        {
            ClearMarker();
            return;
        }

        if (marker != null && target == current)
            return;

        ClearMarker();
        target = current;
        marker = GameObject.CreatePrimitive(PrimitiveType.Sphere);
        marker.name = "Visual Marker";
        var collider = marker.GetComponent<Collider>();
        if (collider != null)
        {
            collider.enabled = false;
            Destroy(collider);
        }

        marker.transform.SetParent(current, false);
        marker.transform.localPosition = Vector3.up * 1.5f;
        marker.transform.localScale = Vector3.one * 0.2f;
    }

    private Transform ResolveTarget()
    {
        // Return a Transform from the game's verified API, or null until the object exists.
        return null;
    }

    private void ClearMarker()
    {
        if (marker != null)
            Destroy(marker);
        marker = null;
        target = null;
    }

    private void OnDestroy()
    {
        ClearMarker();
    }
}
