using ICSharpCode.Decompiler;
using ICSharpCode.Decompiler.CSharp;
using ICSharpCode.Decompiler.Metadata;
using ICSharpCode.Decompiler.TypeSystem;
using System.Reflection.PortableExecutable;

var assembly = args[0];
var resolver = new UniversalAssemblyResolver(assembly, throwOnError: false, targetFramework: null);
foreach (var directory in args.Skip(2))
    resolver.AddSearchDirectory(directory);

var decompiler = new CSharpDecompiler(assembly, resolver, new DecompilerSettings());
if (args[1] == "--mod-sources")
{
    using var stream = File.OpenRead(assembly);
    using var pe = new PEReader(stream);
    var metadata = System.Reflection.Metadata.PEReaderExtensions.GetMetadataReader(pe);
    // The simple BepInEx builder cannot reproduce these binaries faithfully.
    if (metadata.ManifestResources.Count != 0 || !metadata.GetAssemblyDefinition().PublicKey.IsNil)
    {
        Console.Error.WriteLine("Embedded resources or a signed assembly require the original build project.");
        return 2;
    }
    Console.Write(decompiler.DecompileTypesAsString(metadata.GetTopLevelTypeDefinitions()));
}
else
{
    Console.Write(decompiler.DecompileTypeAsString(new FullTypeName(args[1])));
}
return 0;
