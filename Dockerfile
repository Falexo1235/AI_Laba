FROM node:22-alpine@sha256:0a7108bf6c7bf5de370ffb1a3ed6be93d405b43ff159f681a8d18c0e2bc2e402 AS node
FROM mcr.microsoft.com/dotnet/sdk:8.0-bookworm-slim@sha256:1b955f179b02df4f0eb5fadedaa898cbe44d620a64aab52eec72c8e91d1355b5

ENV DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 \
    DOTNET_CLI_HOME=/job \
    HOME=/job \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 curl unzip \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=bind,target=/bootstrap \
    if [ -f /bootstrap/net472.nupkg ]; then \
        cp /bootstrap/net472.nupkg /tmp/net472.nupkg; \
    else \
        curl --fail --silent --show-error --location --http1.1 --retry 3 --retry-all-errors \
          https://api.nuget.org/v3-flatcontainer/microsoft.netframework.referenceassemblies.net472/1.0.3/microsoft.netframework.referenceassemblies.net472.1.0.3.nupkg \
          --output /tmp/net472.nupkg; \
    fi \
    && unzip -q /tmp/net472.nupkg 'build/.NETFramework/*' -d /opt/net472 \
    && rm /tmp/net472.nupkg

COPY inspector/ /opt/inspector-src/
RUN DOTNET_CLI_HOME=/tmp dotnet publish /opt/inspector-src/Inspector.csproj -c Release -o /opt/inspector -p:NuGetAudit=false
COPY decompiler/ /opt/decompiler-src/
ARG WITH_ILSPY=1
RUN --mount=type=bind,target=/bootstrap \
    if [ "$WITH_ILSPY" = "0" ]; then exit 0; fi \
    && if [ -f /bootstrap/ICSharpCode.Decompiler.dll ]; then \
        cp /bootstrap/ICSharpCode.Decompiler.dll /tmp/ICSharpCode.Decompiler.dll; \
    else \
        curl --fail --silent --show-error --location --http1.1 --retry 3 --retry-all-errors \
          https://api.nuget.org/v3-flatcontainer/icsharpcode.decompiler/9.1.0.7988/icsharpcode.decompiler.9.1.0.7988.nupkg \
          --output /tmp/ilspy.nupkg \
        && unzip -jp /tmp/ilspy.nupkg lib/netstandard2.0/ICSharpCode.Decompiler.dll > /tmp/ICSharpCode.Decompiler.dll; \
    fi \
    && DOTNET_CLI_HOME=/tmp dotnet publish /opt/decompiler-src/Decompiler.csproj -c Release -o /opt/decompiler \
       -p:NuGetAudit=false -p:DecompilerAssembly=/tmp/ICSharpCode.Decompiler.dll \
    && rm -f /tmp/ilspy.nupkg /tmp/ICSharpCode.Decompiler.dll
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/ /usr/local/lib/node_modules/
# Keep Node's musl runtime separate from the .NET image's glibc libraries.
COPY --from=node /lib/ld-musl-*.so.1 /lib/
COPY --from=node /usr/lib/libstdc++.so.6 /opt/node-libs/
COPY --from=node /usr/lib/libgcc_s.so.1 /opt/node-libs/
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && for loader in /lib/ld-musl-*.so.1; do \
        arch="${loader#/lib/ld-musl-}"; arch="${arch%.so.1}"; \
        echo /opt/node-libs:/lib > "/etc/ld-musl-$arch.path"; \
    done \
    && node --version && npm --version && pwsh --version
RUN mkdir -p /job /inputs /workspace-source
COPY sandbox/__init__.py sandbox/scope.py sandbox/worker.py /opt/mod-assistant/sandbox/
ENV PYTHONPATH=/opt/mod-assistant
USER 10001:10001
WORKDIR /job
ENTRYPOINT ["python3", "-P", "-u", "-m", "sandbox.worker"]
