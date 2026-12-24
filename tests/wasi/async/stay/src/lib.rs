//! A program that runs until it is told to end (D-102): a signal cancels its task, so the
//! future is dropped, and with it everything it holds.
wit_bindgen::generate!({ path: "../wit", world: "stay-w" });

use exports::wasi::cli::run::Guest;

struct Stay;
struct Notes(u32);

impl Drop for Notes {
    fn drop(&mut self) {
        println!("{} notes put away", self.0);
    }
}

impl Guest for Stay {
    async fn run() -> Result<(), ()> {
        let mut notes = Notes(0);
        for _ in 0..3 {
            wit_bindgen::yield_async().await;
            notes.0 += 1;
        }
        println!("ready");
        std::future::pending::<()>().await;
        Ok(())
    }
}

export!(Stay);
