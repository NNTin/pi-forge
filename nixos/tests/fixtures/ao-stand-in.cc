// Stands in for the AO daemon in ao-service-vm.nix. It uses libstdc++, which
// the loader has to find, like the libraries of the bundled programs.
#include <iostream>
#include <string>
#include <unistd.h>

int main(int argc, char **argv) {
  const std::string command = argc > 1 ? argv[1] : "";
  std::cout << "ao stand-in " << command << std::endl;
  if (command == "daemon") pause();
}
