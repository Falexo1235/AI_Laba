using System.Reflection.Metadata;
using System.Reflection.PortableExecutable;
using System.Text.Json;

if (args[0] == "verify-plugin")
{
    using var stream = File.OpenRead(args[1]);
    using var assembly = new PEReader(stream);
    var metadata = assembly.GetMetadataReader();
    var plugins = metadata.TypeDefinitions
        .Where(handle => metadata.GetTypeDefinition(handle).GetCustomAttributes()
            .Any(attribute => IsPluginAttribute(metadata, attribute)))
        .Select(handle => FullName(metadata, handle));
    Console.WriteLine(JsonSerializer.Serialize(new { plugins }));
    return;
}

if (args[0] == "managed")
{
    Console.WriteLine(JsonSerializer.Serialize(args.Skip(1).Where(IsManagedAssembly)));
    return;
}

var query = args[1].Trim();
var terms = query.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries);
var joined = string.Concat(terms);
const int limit = 30;
var best = new PriorityQueue<SymbolMatch, (int, int)>();
var skipped = new List<string>();
var total = 0;

void Record(SymbolMatch hit, int rank)
{
    best.Enqueue(hit, (-rank, -total++));
    if (best.Count > limit)
        best.Dequeue();
}

foreach (var path in args.Skip(2))
{
    var assemblyId = Path.GetRelativePath("/inputs", path);
    try
    {
        using var stream = File.OpenRead(path);
        using var assembly = new PEReader(stream);
        if (!assembly.HasMetadata)
        {
            skipped.Add(assemblyId);
            continue;
        }

        var metadata = assembly.GetMetadataReader();
        foreach (var handle in metadata.TypeDefinitions)
        {
            var type = metadata.GetTypeDefinition(handle);
            var typeName = FullName(metadata, handle);
            if (typeName == "<Module>")
                continue;

            var typeRank = MatchRank(metadata.GetString(type.Name), typeName, query, joined, terms);
            if (typeRank >= 0)
                Record(new SymbolMatch(assemblyId, typeName, null, null), 2 * typeRank);

            foreach (var methodHandle in type.GetMethods())
            {
                var method = metadata.GetMethodDefinition(methodHandle);
                var methodName = metadata.GetString(method.Name);
                var member = methodName.StartsWith("get_") || methodName.StartsWith("set_") ? methodName[4..] : methodName;
                var methodRank = MatchRank(member, methodName, query, joined, terms);
                if (methodRank >= 0)
                {
                    var parameters = method.GetParameters().Count(parameter =>
                        metadata.GetParameter(parameter).SequenceNumber > 0);
                    Record(new SymbolMatch(assemblyId, typeName, methodName, parameters), 2 * methodRank + 1);
                }
            }
        }
    }
    catch (BadImageFormatException)
    {
        skipped.Add(assemblyId);
    }

}

var matches = best.UnorderedItems.OrderByDescending(item => item.Priority).Select(item => item.Element);
Console.WriteLine(JsonSerializer.Serialize(new { matches, skipped, total, limitReached = total > limit }));

static int MatchRank(string name, string fullName, string query, string joined, string[] terms)
{
    const StringComparison comparison = StringComparison.OrdinalIgnoreCase;
    if (name.Equals(joined, comparison) || fullName.Equals(query, comparison))
        return 0;
    if (name.StartsWith(joined, comparison))
        return 1;
    if (fullName.Contains(query, comparison) || name.Contains(joined, comparison))
        return 2;
    return terms.Length > 1 && terms.All(term => name.Contains(term, comparison)) ? 3 : -1;
}

static string FullName(MetadataReader metadata, TypeDefinitionHandle handle)
{
    var names = new List<string>();
    // Nested type metadata may be malformed. Bound parent traversal.
    for (var depth = 0; !handle.IsNil && depth < 64; depth++)
    {
        var type = metadata.GetTypeDefinition(handle);
        var name = metadata.GetString(type.Name);
        var parent = type.GetDeclaringType();
        var ns = metadata.GetString(type.Namespace);
        names.Add(parent.IsNil && ns.Length > 0 ? ns + "." + name : name);
        handle = parent;
    }
    names.Reverse();
    return string.Join("+", names);
}

static bool IsPluginAttribute(MetadataReader metadata, CustomAttributeHandle handle)
{
    var constructor = metadata.GetCustomAttribute(handle).Constructor;
    if (constructor.Kind != HandleKind.MemberReference)
        return false;
    var parent = metadata.GetMemberReference((MemberReferenceHandle)constructor).Parent;
    if (parent.Kind != HandleKind.TypeReference)
        return false;
    var type = metadata.GetTypeReference((TypeReferenceHandle)parent);
    return metadata.StringComparer.Equals(type.Namespace, "BepInEx")
        && metadata.StringComparer.Equals(type.Name, "BepInPlugin")
        && type.ResolutionScope.Kind == HandleKind.AssemblyReference
        && metadata.StringComparer.Equals(
            metadata.GetAssemblyReference((AssemblyReferenceHandle)type.ResolutionScope).Name, "BepInEx");
}

static bool IsManagedAssembly(string path)
{
    try
    {
        using var stream = File.OpenRead(path);
        using var assembly = new PEReader(stream);
        return assembly.HasMetadata && assembly.GetMetadataReader().IsAssembly;
    }
    catch (BadImageFormatException)
    {
        return false;
    }
}

record SymbolMatch(string assembly, string type, string? method, int? parameters);
