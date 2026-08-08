### Bugs

- When i use quality preset with response format flac, the generated audio is still a wav file, and the content type is
  audio/wav instead of audio/flac.
- Check if the properties selected in the preset are actually being applied to the generated audio, e.g. if the sample
  rate is actually 24000 Hz when using the quality preset.