# nvcc and zig on PATH, for building GPU inference engines (TensorFold and
# friends) for the RTX PRO 6000 (Blackwell, sm_120).
#
# CUDA 13.2, not nixpkgs' default 12.9: it is the newest set that the 595
# driver supports without a compatibility package. Keep it at or below the
# "CUDA Version" nvidia-smi prints when bumping the driver pin.
#
# nixpkgs splits the toolkit, and cuda_nvcc alone cannot compile a file that
# includes cuda_runtime.h: that header is in cuda_cudart, and the crt/ headers
# it includes are in cuda_crt. The wrapper adds both, and the runtime library,
# through nvcc's own environment hook; the merged `cudatoolkit`
# would also do it, at several GB of libraries nothing here links.
{ inputs, lib, pkgs, ... }:

let
  cuda = pkgs.cudaPackages_13_2;
  runtime = cuda.cuda_cudart;

  nvcc = pkgs.runCommand "nvcc-${cuda.cuda_nvcc.version}"
    { nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
    mkdir -p "$out/bin"
    for tool in ${cuda.cuda_nvcc}/bin/*; do
      [ -f "$tool" ] && [ -x "$tool" ] && ln -s "$tool" "$out/bin/"
    done
    rm "$out/bin/nvcc"
    makeWrapper ${cuda.cuda_nvcc}/bin/nvcc "$out/bin/nvcc" \
      --prefix NVCC_PREPEND_FLAGS ' ' \
      "-I${lib.getDev runtime}/include -I${lib.getDev cuda.cuda_crt}/include -L${lib.getLib runtime}/lib"
  '';
in
{
  environment.systemPackages = [
    nvcc
    # Exactly 0.17: zig breaks source compatibility every release and the
    # engines pin it. The system nixpkgs stops at 0.16, so this comes from the
    # newer revision flake.nix already pins for kitty.
    inputs.nixpkgs-kitty.legacyPackages.${pkgs.stdenv.hostPlatform.system}.zig_0_17
  ];
}
