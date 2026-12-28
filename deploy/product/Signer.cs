// Build workstation only. No signing secret is stored in the product.
using System;
using System.IO;
using System.Security.Cryptography;
class Signer {
    static int Main(string[] args) {
        if (args.Length < 2) return 2;
        using (var rsa = new RSACryptoServiceProvider(3072)) {
            rsa.PersistKeyInCsp = false;
            if (args[0] == "create") {
                using (var f = new BinaryWriter(File.Open(args[1], FileMode.CreateNew))) {
                    f.Write(ProtectedData.Protect(rsa.ExportCspBlob(true), null, DataProtectionScope.CurrentUser));
                }
            } else {
                rsa.ImportCspBlob(ProtectedData.Unprotect(File.ReadAllBytes(args[1]),null,DataProtectionScope.CurrentUser));
                if (args[0] == "sign") File.WriteAllBytes(args[3], rsa.SignData(File.ReadAllBytes(args[2]), "SHA256"));
                else if (args[0] != "public") return 2;
            }
            Console.WriteLine(Convert.ToBase64String(rsa.ExportCspBlob(false)));
        }
        return 0;
    }
}
